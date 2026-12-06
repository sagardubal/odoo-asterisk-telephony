<?php
// Copyright 2026 Sagar Dubal
// License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
//
// FreePBX 17 extension helper for the PBX connector (pbxadmin.py).
// Run as root by the connector: php pbx-ext.php < request.json
//
// Input, one JSON object on stdin:
//   {"op": "list"}
//   {"op": "apply", "actions": [{"action": "create", "number": "139",
//        "name": "Kim", "kind": "pjsip"|"webrtc", "secret": "...",
//        "max_contacts": 3, "message_context": "messages",
//        "recording": "force", "sip": {"webrtc": "yes"}}, ...]}
//   actions: create | update (name, max_contacts) | set_password | delete
//   create / update may carry "cid_number": the internal caller
//   ID number, e.g. a browser phone 99117 presenting its person's desk 117:
//   sip callerid "Name <cid>", AMPUSER/<ext>/cidnum = cid, cidname = name.
//   "" = the extension's own number. Absent = caller ID left as it is.
//   (the connector turns disable/enable into set_password)
// Output: ONE JSON line on stdout ({"ok": true, ...} or {"ok": false,
// "error": "..."}). Secrets are printed only by "list" (Odoo stores them).
//
// How (FreePBX core release/17.0, Core.class.php / PJSip driver):
// - create: Core->processQuickCreate('pjsip', ...) - the same call as the
//   GUI's quick create and the GraphQL addExtension; voicemail and UCP
//   hooks are told "no". webrtc is not copied by quick create, so the
//   browser keys are written to the `sip` table afterwards.
// - update / set_password: the `sip` table (one row per keyword) plus
//   users.name / devices.description / AMPUSER/<ext>/cidname for a name.
//   Core has no edit API; the GUI deletes and re-adds, which would also
//   reset settings we do not manage.
// - delete: delDevice(ext, true) + delUser(ext), as GraphQL deleteExtension;
//   a user record left behind (seen on WebRTC 99169, 12 Oct 2026) is removed
//   and reported as a note. Create removes such a leftover first.
// - after create, BOTH halves are checked: on 2 Oct 2026 quick create made
//   the device of 991361 but no `users` row and still reported success.
//   A missing user is added with Core->addUser(generateDefaultUserSettings)
//   and checked again; still missing = an error for Odoo (pbx_state error).
//   The result then carries a "note" saying what was repaired.
// No reload here: the connector runs one debounced `fwconsole reload`.

$bootstrap_settings['freepbx_auth'] = false;
$conf = getenv('PBX_FREEPBX_CONF') ?: '/etc/freepbx.conf';

function pbx_out($data)
{
    while (ob_get_level() > 0) {
        ob_end_clean();  // FreePBX may print notices; stdout is ours
    }
    echo json_encode($data), "\n";
    exit(empty($data['ok']) ? 1 : 0);
}

function pbx_valid_number($n)
{
    return is_string($n) && preg_match('/^\d{2,8}$/', $n);
}

function pbx_valid_name($s)
{
    return is_string($s) && preg_match('/^[A-Za-z0-9][A-Za-z0-9 .,&()\'\/_+-]{0,49}$/', $s);
}

function pbx_valid_secret($s)
{
    return is_string($s) && preg_match('/^[A-Za-z0-9]{12,64}$/', $s);
}

function pbx_sip_set($db, $ext, $key, $value)
{
    // UPSERT: older devices may lack a row for this keyword
    $db->prepare('DELETE FROM sip WHERE id = ? AND keyword = ?')->execute([$ext, $key]);
    $db->prepare('INSERT INTO sip (id, keyword, data, flags) VALUES (?, ?, ?, 0)')
        ->execute([$ext, $key, (string)$value]);
}

function pbx_astman($fp)
{
    global $astman;
    if (isset($fp->astman) && $fp->astman) {
        return $fp->astman;
    }
    return $astman;
}

function pbx_list($fp)
{
    $db = $fp->Database;
    $rows = $db->query(
        "SELECT u.extension AS number, u.name AS name, d.tech AS tech
           FROM users u JOIN devices d ON d.id = u.extension
          WHERE d.tech = 'pjsip' ORDER BY u.extension"
    )->fetchAll(PDO::FETCH_ASSOC);
    $keys = [];
    $st = $db->query(
        "SELECT id, keyword, data FROM sip
          WHERE keyword IN ('secret', 'webrtc', 'max_contacts', 'message_context')"
    );
    foreach ($st->fetchAll(PDO::FETCH_ASSOC) as $r) {
        $keys[$r['id']][$r['keyword']] = $r['data'];
    }
    $out = [];
    foreach ($rows as $r) {
        $k = isset($keys[$r['number']]) ? $keys[$r['number']] : [];
        $out[] = [
            'number' => (string)$r['number'],
            'name' => (string)$r['name'],
            'tech' => (string)$r['tech'],
            'secret' => isset($k['secret']) ? $k['secret'] : '',
            'webrtc' => isset($k['webrtc']) ? $k['webrtc'] : 'no',
            'max_contacts' => isset($k['max_contacts']) ? (int)$k['max_contacts'] : 1,
            'message_context' => isset($k['message_context']) ? $k['message_context'] : '',
        ];
    }
    return $out;
}

// 12 Oct 2026: a user record with no device behind it (left by an
// earlier delete) blocked re-creating the number ("already exists") while
// FreePBX itself could not use it. Remove such a leftover; "" or a note.
function pbx_drop_orphan_user($fp, $n)
{
    if ($fp->Core->getDevice($n) || !$fp->Core->getUser($n)) {
        return '';
    }
    $fp->Core->delUser($n);
    if ($fp->Core->getUser($n)) {
        $fp->Database->prepare('DELETE FROM users WHERE extension = ?')->execute([$n]);
    }
    if ($fp->Core->getUser($n)) {
        throw new Exception('a leftover user record without a device could not be removed');
    }
    return 'removed a leftover user record (no device)';
}

function pbx_create($fp, $a)
{
    $core = $fp->Core;
    $n = $a['number'];
    if ($core->getDevice($n)) {
        throw new Exception('extension already exists on FreePBX');
    }
    $orphan = pbx_drop_orphan_user($fp, $n);
    $rec = in_array($a['recording'] ?? 'force', ['force', 'yes', 'dontcare', 'no', 'never'], true)
        ? $a['recording'] : 'force';
    $mc = max(1, min(10, (int)($a['max_contacts'] ?? 1)));
    $data = [
        'name' => $a['name'],
        'secret' => $a['secret'],
        'max_contacts' => $mc,
        'outboundcid' => '',
        'email' => '',
        'vm' => 'no',
        'vmpwd' => '',
        'um' => 'no',
        'message_context' => $a['message_context'] ?? '',
        'recording_in_external' => $rec,
        'recording_out_external' => $rec,
        'recording_in_internal' => $rec,
        'recording_out_internal' => $rec,
        'recording_ondemand' => 'disabled',
        'recording_priority' => '10',
    ];
    $res = $core->processQuickCreate('pjsip', $n, $data);
    if (is_array($res) && array_key_exists('status', $res) && !$res['status']) {
        throw new Exception(isset($res['message']) ? (string)$res['message'] : 'quick create failed');
    }
    $note = pbx_verify_created($core, $n, $a['name'], $rec);
    $db = $fp->Database;
    // quick create forces max_contacts to its own default for some versions
    pbx_sip_set($db, $n, 'max_contacts', $mc);
    foreach (($a['sip'] ?? []) as $key => $value) {
        if (!preg_match('/^[a-z_]{2,30}$/', $key) || !preg_match('/^[A-Za-z0-9_.-]{0,30}$/', (string)$value)) {
            continue;
        }
        pbx_sip_set($db, $n, $key, $value);
    }
    return trim($orphan . ($orphan && $note ? '; ' : '') . $note);
}

// Quick create must leave a device AND a user. Returns "" or a repair note;
// throws when the extension is still incomplete.
function pbx_verify_created($core, $n, $name, $rec)
{
    if (!$core->getDevice($n)) {
        throw new Exception('quick create reported success but FreePBX has no device for it');
    }
    if ($core->getUser($n)) {
        return '';
    }
    if (method_exists($core, 'generateDefaultUserSettings')) {
        $settings = $core->generateDefaultUserSettings($n, $name);
    } else {
        $settings = ['name' => $name, 'outboundcid' => '', 'sipname' => '', 'ringtimer' => 0,
                     'noanswer' => '', 'recording' => '', 'password' => '', 'callwaiting' => 'enabled'];
    }
    $settings['name'] = $name;
    $settings['outboundcid'] = '';
    foreach (['recording_in_external', 'recording_out_external', 'recording_in_internal',
              'recording_out_internal'] as $key) {
        $settings[$key] = $rec;
    }
    $settings['recording_ondemand'] = 'disabled';
    $settings['recording_priority'] = '10';
    try {
        $core->addUser($n, $settings);
    } catch (\Throwable $e) {
        throw new Exception('device created but the user record is missing and could not be added: '
            . substr(str_replace(["\r", "\n"], ' ', $e->getMessage()), 0, 120));
    }
    if (!$core->getUser($n)) {
        throw new Exception('device created but FreePBX did not create the user record (users table); '
            . 'add it in the FreePBX GUI or delete the extension and push again');
    }
    return 'user record was missing after quick create; added';
}

function pbx_update($fp, $a)
{
    $core = $fp->Core;
    $n = $a['number'];
    if (!$core->getDevice($n)) {
        throw new Exception('extension not found on FreePBX');
    }
    $db = $fp->Database;
    $name = $a['name'];
    $db->prepare('UPDATE users SET name = ? WHERE extension = ?')->execute([$name, $n]);
    $db->prepare('UPDATE devices SET description = ? WHERE id = ?')->execute([$name, $n]);
    pbx_sip_set($db, $n, 'callerid', $name . ' <' . $n . '>');
    if (!empty($a['max_contacts'])) {
        pbx_sip_set($db, $n, 'max_contacts', max(1, min(10, (int)$a['max_contacts'])));
    }
    $am = pbx_astman($fp);
    if ($am) {
        $am->database_put('AMPUSER', $n . '/cidname', $name);
    }
    if (array_key_exists('cid_number', $a)) {
        pbx_set_cid($fp, $n, $name, (string)$a['cid_number']);
    }
}

function pbx_set_cid($fp, $n, $name, $cid)
{
    $num = ($cid === '' || $cid === null) ? $n : $cid;
    pbx_sip_set($fp->Database, $n, 'callerid', $name . ' <' . $num . '>');
    $am = pbx_astman($fp);
    if ($am) {
        $am->database_put('AMPUSER', $n . '/cidnum', $num);
        $am->database_put('AMPUSER', $n . '/cidname', $name);
    }
}

function pbx_set_password($fp, $a)
{
    $n = $a['number'];
    if (!$fp->Core->getDevice($n)) {
        throw new Exception('extension not found on FreePBX');
    }
    pbx_sip_set($fp->Database, $n, 'secret', $a['secret']);
}

function pbx_delete($fp, $a)
{
    $core = $fp->Core;
    $n = $a['number'];
    if (!$core->getDevice($n)) {
        // only a leftover user record: remove it, the number is then gone
        $note = pbx_drop_orphan_user($fp, $n);
        if ($note) {
            return $note;
        }
        throw new Exception('extension not found on FreePBX');
    }
    $core->delDevice($n, true);
    $core->delUser($n);
    // 12 Oct 2026: 99169 (WebRTC) kept its user record after this; FreePBX
    // then answers "No matching endpoint" and a later create fails. Check.
    if ($core->getUser($n)) {
        $fp->Database->prepare('DELETE FROM users WHERE extension = ?')->execute([$n]);
        if ($core->getUser($n)) {
            throw new Exception('device deleted but the user record could not be removed');
        }
        return 'user record was left after delete; removed';
    }
    return '';
}

function pbx_apply($fp, $actions)
{
    $results = [];
    foreach ($actions as $a) {
        $n = isset($a['number']) ? (string)$a['number'] : '';
        $act = isset($a['action']) ? (string)$a['action'] : '';
        $err = '';
        $note = '';
        if (!pbx_valid_number($n)) {
            $err = 'bad number';
        } elseif (in_array($act, ['create', 'update'], true) && !pbx_valid_name($a['name'] ?? null)) {
            $err = 'bad name';
        } elseif (in_array($act, ['create', 'set_password'], true) && !pbx_valid_secret($a['secret'] ?? null)) {
            $err = 'bad secret';
        } elseif ($act === 'create' && !in_array($a['kind'] ?? '', ['pjsip', 'webrtc'], true)) {
            $err = 'bad kind';
        } elseif (array_key_exists('cid_number', $a) && $a['cid_number'] !== ''
            && !pbx_valid_number($a['cid_number'])) {
            $err = 'bad cid_number';
        }
        if (!$err) {
            try {
                switch ($act) {
                    case 'create':
                        $note = pbx_create($fp, $a);
                        if (array_key_exists('cid_number', $a) && $a['cid_number'] !== '') {
                            pbx_set_cid($fp, $n, $a['name'], (string)$a['cid_number']);
                        }
                        break;
                    case 'update':
                        pbx_update($fp, $a);
                        break;
                    case 'set_password':
                        pbx_set_password($fp, $a);
                        break;
                    case 'delete':
                        $note = pbx_delete($fp, $a);
                        break;
                    default:
                        $err = 'unknown action';
                }
            } catch (\Throwable $e) {
                // messages from FreePBX never contain the secret we passed
                $err = substr(str_replace(["\r", "\n"], ' ', $e->getMessage()), 0, 200);
            }
        }
        $results[] = ['number' => $n, 'action' => $act, 'ok' => $err === '', 'error' => $err,
                      'note' => $err === '' ? (string)$note : ''];
    }
    if (function_exists('needreload')) {
        needreload();
    }
    return $results;
}

ob_start();
$raw = stream_get_contents(STDIN);
$in = json_decode($raw, true);
if (!is_array($in) || !isset($in['op'])) {
    pbx_out(['ok' => false, 'error' => 'bad request']);
}
try {
    include $conf;
    $fp = \FreePBX::Create();
} catch (\Throwable $e) {
    pbx_out(['ok' => false, 'error' => 'FreePBX bootstrap failed: ' . substr($e->getMessage(), 0, 150)]);
}
if ($in['op'] === 'list') {
    pbx_out(['ok' => true, 'extensions' => pbx_list($fp)]);
}
if ($in['op'] === 'apply' && isset($in['actions']) && is_array($in['actions'])) {
    pbx_out(['ok' => true, 'results' => pbx_apply($fp, $in['actions'])]);
}
pbx_out(['ok' => false, 'error' => 'unknown op']);
