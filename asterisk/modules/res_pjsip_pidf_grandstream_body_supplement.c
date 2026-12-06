/*
 * PIDF presence supplement for Grandstream phones (GRP26xx "Presence Watcher").
 *
 * Copyright 2026 Sagar Dubal
 *
 * This program is free software, distributed under the terms of the
 * GNU General Public License Version 2 only (GPL-2.0-only). See
 * LICENSE-GPL-2.0 in this directory.
 *
 * Asterisk's PIDF body says "Ready" / "On the phone" / "Unavailable". Grandstream phones
 * grey out every Presence Watcher key with that body. This supplement rewrites the PIDF
 * sent to subscribers whose User-Agent matches (default "grandstream") with wording read
 * from /etc/asterisk/gs_presence.conf, so the key shows online / busy / offline.
 * Other subscribers (softphones, BLF keys) are not touched.
 *
 * Reload the wording without rebuilding:  module reload res_pjsip_pidf_grandstream_body_supplement.so
 * Undo:                                   module unload res_pjsip_pidf_grandstream_body_supplement.so
 *
 * Built against asterisk22-devel 22.x and the bundled pjproject. The module must be built
 * with the same build options as the running Asterisk (see ../README.md).
 */

	<depend>res_pjsip</depend>
	<depend>res_pjsip_pubsub</depend>
	<support_level>extended</support_level>
 ***/

#include "asterisk.h"

#include <pjsip.h>
#include <pjsip_simple.h>
#include <pjlib.h>

#include "asterisk/module.h"
#include "asterisk/astobj2.h"
#include "asterisk/config.h"
#include "asterisk/devicestate.h"
#include "asterisk/pbx.h"
#include "asterisk/lock.h"
#include "asterisk/strings.h"
#include "asterisk/utils.h"
#include "asterisk/res_pjsip.h"
#include "asterisk/res_pjsip_pubsub.h"
#include "asterisk/res_pjsip_presence_xml.h"
#include "asterisk/res_pjsip_body_generator_types.h"

#define CONF_FILE "gs_presence.conf"
#define TXT 64

enum gs_state { GS_IDLE, GS_BUSY, GS_RINGING, GS_HOLD, GS_OFFLINE, GS_STATES };
static const char *state_names[GS_STATES] = { "idle", "busy", "ringing", "hold", "offline" };

struct gs_state_conf {
	char note[TXT];        /* top-level <note>; empty = leave Asterisk's */
	char person_note[TXT]; /* <dm:note> inside <dm:person>; empty = none */
	char activity[TXT];    /* <rpid:activities><rpid:X/>; empty = none */
	int basic;             /* 1 open, 0 closed, -1 keep */
};

struct gs_conf {
	char match_ua[TXT];
	int fix_contact;
	int enabled;
	struct gs_state_conf st[GS_STATES];
};

static struct gs_conf conf;
AST_RWLOCK_DEFINE_STATIC(conf_lock);

static void set_defaults(struct gs_conf *c)
{
	memset(c, 0, sizeof(*c));
	c->enabled = 1;
	c->fix_contact = 1;
	ast_copy_string(c->match_ua, "grandstream", TXT);
	ast_copy_string(c->st[GS_IDLE].note, "Available", TXT);
	ast_copy_string(c->st[GS_IDLE].person_note, "Available", TXT);
	c->st[GS_IDLE].basic = 1;
	ast_copy_string(c->st[GS_BUSY].note, "On the phone", TXT);
	ast_copy_string(c->st[GS_BUSY].person_note, "On the phone", TXT);
	ast_copy_string(c->st[GS_BUSY].activity, "on-the-phone", TXT);
	c->st[GS_BUSY].basic = 1;
	ast_copy_string(c->st[GS_RINGING].note, "Ringing", TXT);
	ast_copy_string(c->st[GS_RINGING].person_note, "Ringing", TXT);
	ast_copy_string(c->st[GS_RINGING].activity, "on-the-phone", TXT);
	c->st[GS_RINGING].basic = 1;
	ast_copy_string(c->st[GS_HOLD].note, "On hold", TXT);
	ast_copy_string(c->st[GS_HOLD].person_note, "On hold", TXT);
	ast_copy_string(c->st[GS_HOLD].activity, "on-the-phone", TXT);
	c->st[GS_HOLD].basic = 1;
	ast_copy_string(c->st[GS_OFFLINE].note, "Unavailable", TXT);
	ast_copy_string(c->st[GS_OFFLINE].person_note, "Unavailable", TXT);
	c->st[GS_OFFLINE].basic = 0;
}

static void load_conf(void)
{
	struct ast_flags flags = { 0 };
	struct ast_config *cfg;
	struct gs_conf c;
	const char *v;
	int i;

	set_defaults(&c);
	cfg = ast_config_load(CONF_FILE, flags);
	if (cfg && cfg != CONFIG_STATUS_FILEINVALID) {
		if ((v = ast_variable_retrieve(cfg, "general", "enabled"))) {
			c.enabled = ast_true(v);
		}
		if ((v = ast_variable_retrieve(cfg, "general", "match_ua"))) {
			ast_copy_string(c.match_ua, v, TXT);
			ast_str_to_lower(c.match_ua);
		}
		if ((v = ast_variable_retrieve(cfg, "general", "fix_contact"))) {
			c.fix_contact = ast_true(v);
		}
		for (i = 0; i < GS_STATES; i++) {
			struct gs_state_conf *s = &c.st[i];
			if ((v = ast_variable_retrieve(cfg, state_names[i], "note"))) {
				ast_copy_string(s->note, v, TXT);
			}
			if ((v = ast_variable_retrieve(cfg, state_names[i], "person_note"))) {
				ast_copy_string(s->person_note, v, TXT);
			}
			if ((v = ast_variable_retrieve(cfg, state_names[i], "activity"))) {
				ast_copy_string(s->activity, v, TXT);
			}
			if ((v = ast_variable_retrieve(cfg, state_names[i], "basic"))) {
				s->basic = !strcasecmp(v, "open") ? 1 : !strcasecmp(v, "closed") ? 0 : -1;
			}
		}
		ast_config_destroy(cfg);
	} else {
		ast_log(LOG_NOTICE, "%s not found or invalid, using built-in Grandstream presence wording\n", CONF_FILE);
	}

	ast_rwlock_wrlock(&conf_lock);
	conf = c;
	ast_rwlock_unlock(&conf_lock);
}

static enum gs_state map_state(enum ast_extension_states s)
{
	if (s < 0) {
		return GS_OFFLINE; /* deactivated / removed */
	}
	if (s & AST_EXTENSION_RINGING) {
		return GS_RINGING;
	}
	if (s & AST_EXTENSION_ONHOLD) {
		return GS_HOLD;
	}
	if (s & (AST_EXTENSION_INUSE | AST_EXTENSION_BUSY)) {
		return GS_BUSY;
	}
	if (s & AST_EXTENSION_UNAVAILABLE) {
		return GS_OFFLINE;
	}
	return GS_IDLE;
}

/*
 * An extension created after Asterisk started that nobody has registered on
 * yet keeps its endpoint state "unknown", and the hint shows it as idle.
 * Idle only counts when one of its PJSIP devices is really "not in use".
 */
static int has_online_pjsip_device(struct ao2_container *info)
{
	struct ao2_iterator it;
	struct ast_device_state_info *dev;
	int pjsip = 0, online = 0;

	if (!info) {
		return 1; /* nothing to go by: keep Asterisk's idle */
	}
	it = ao2_iterator_init(info, 0);
	while ((dev = ao2_iterator_next(&it))) {
		if (!strncasecmp(dev->device_name, "PJSIP/", 6)) {
			pjsip = 1;
			if (dev->device_state == AST_DEVICE_NOT_INUSE) {
				online = 1;
			}
		}
		ao2_ref(dev, -1);
	}
	ao2_iterator_destroy(&it);
	return !pjsip || online;
}

static void set_content(pj_pool_t *pool, pj_xml_node *node, const char *text)
{
	char sanitized[256];

	ast_sip_sanitize_xml(text, sanitized, sizeof(sanitized));
	pj_strdup2(pool, &node->content, sanitized);
}

static void ensure_attr(pj_pool_t *pool, pj_xml_node *node, const char *name, const char *value)
{
	pj_str_t n;

	if (!pj_xml_find_attr(node, pj_cstr(&n, name), NULL)) {
		ast_sip_presence_xml_create_attr(pool, node, name, value);
	}
}

static int pidf_supplement_body(void *body, void *data)
{
	pjpidf_pres *pres = body;
	struct ast_sip_exten_state_data *state_data = data;
	pj_pool_t *pool = state_data->pool;
	struct gs_state_conf s;
	enum gs_state state;
	pjpidf_tuple *tuple;
	pj_xml_node *node, *person;
	pj_str_t name;
	int fix_contact;

	ast_rwlock_rdlock(&conf_lock);
	if (!conf.enabled || ast_strlen_zero(state_data->user_agent)
		|| (!ast_strlen_zero(conf.match_ua) && !strstr(state_data->user_agent, conf.match_ua))) {
		ast_rwlock_unlock(&conf_lock);
		return 0;
	}
	state = map_state(state_data->exten_state);
	if (state == GS_IDLE && !has_online_pjsip_device(state_data->device_state_info)) {
		state = GS_OFFLINE;
	}
	s = conf.st[state];
	fix_contact = conf.fix_contact;
	ast_rwlock_unlock(&conf_lock);

	/* Top-level <note> */
	if (!ast_strlen_zero(s.note) && (node = pj_xml_find_node(pres, pj_cstr(&name, "note")))) {
		set_content(pool, node, s.note);
	}

	/* Tuple: basic status, and contact = the watched extension (Asterisk puts the watcher there) */
	tuple = pjpidf_pres_get_first_tuple(pres);
	if (tuple) {
		if (s.basic >= 0) {
			pjpidf_status_set_basic_open(pjpidf_tuple_get_status(tuple), s.basic);
		}
		if (fix_contact) {
			pj_xml_attr *entity = pj_xml_find_attr(pres, pj_cstr(&name, "entity"), NULL);
			if (entity) {
				pjpidf_tuple_set_contact(pool, tuple, &entity->value);
			}
		}
	}

	/* Replace any <dm:person> (the Eyebeam supplement adds one for every phone) */
	while ((node = pj_xml_find_node(pres, pj_cstr(&name, "dm:person")))) {
		pj_list_erase(node);
	}
	if (ast_strlen_zero(s.activity) && ast_strlen_zero(s.person_note)) {
		return 0;
	}
	person = ast_sip_presence_xml_create_node(pool, pres, "dm:person");
	if (!person) {
		return 0;
	}
	ast_sip_presence_xml_create_attr(pool, person, "id", "p1");
	if (!ast_strlen_zero(s.activity)) {
		char act[TXT + 8];
		pj_xml_node *activities = ast_sip_presence_xml_create_node(pool, person, "rpid:activities");

		snprintf(act, sizeof(act), "rpid:%s", s.activity);
		if (activities) {
			ast_sip_presence_xml_create_node(pool, activities, act);
		}
	}
	if (!ast_strlen_zero(s.person_note)) {
		pj_xml_node *pnote = ast_sip_presence_xml_create_node(pool, person, "dm:note");
		if (pnote) {
			set_content(pool, pnote, s.person_note);
		}
	}
	ensure_attr(pool, pres, "xmlns:dm", "urn:ietf:params:xml:ns:pidf:data-model");
	ensure_attr(pool, pres, "xmlns:rpid", "urn:ietf:params:xml:ns:pidf:rpid");
	return 0;
}

static struct ast_sip_pubsub_body_supplement pidf_supplement = {
	.type = "application",
	.subtype = "pidf+xml",
	.supplement_body = pidf_supplement_body,
};

static int reload_module(void)
{
	load_conf();
	return 0;
}

static int load_module(void)
{
	load_conf();
	if (ast_sip_pubsub_register_body_supplement(&pidf_supplement)) {
		return AST_MODULE_LOAD_DECLINE;
	}
	return AST_MODULE_LOAD_SUCCESS;
}

static int unload_module(void)
{
	ast_sip_pubsub_unregister_body_supplement(&pidf_supplement);
	return 0;
}

/* Loads after the Eyebeam supplement, so its <dm:person> is already there to replace. */
AST_MODULE_INFO(ASTERISK_GPL_KEY, AST_MODFLAG_LOAD_ORDER, "PIDF Grandstream presence supplement",
	.support_level = AST_MODULE_SUPPORT_EXTENDED,
	.load = load_module,
	.unload = unload_module,
	.reload = reload_module,
	.load_pri = AST_MODPRI_APP_DEPEND,
	.requires = "res_pjsip,res_pjsip_pubsub",
);
