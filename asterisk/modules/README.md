# Grandstream presence module

Licence: GPL-2.0-only (this C module links into Asterisk, which is GPL-2.0-only).
The GPL-2.0 text is in `LICENSE-GPL-2.0` next to this file.
The rest of this repo may use a different licence. Copyright 2026 Sagar Dubal.

**Problem.** Grandstream GRP26xx phones set to *Presence Watcher* grey out every key on FreePBX:
Asterisk's presence message says "Ready" for an idle extension and leaves the person status empty.

**Fix.** `res_pjsip_pidf_grandstream_body_supplement.so` is an Asterisk body supplement (same kind
as the stock Eyebeam supplement). It changes the presence message only for subscribers whose
User-Agent contains `grandstream`:
- the wording per state comes from `/etc/asterisk/gs_presence.conf`;
- the tuple contact is set to the watched extension;
- a `<dm:person>` element carries the activity and note.

Softphone and BLF (dialog) subscriptions are not touched. States: `idle`, `busy`, `ringing`,
`hold`, `offline`.

## Build
No binary is shipped. The module must match the build options of your Asterisk.
```
modules/build.sh --version 22.11.0            # x86-64; add --arch linux/arm64 for a Pi
```
Compare the printed `AST_BUILDOPT_SUM` with `/usr/include/asterisk/buildopts.h` of your install
(Sangoma package `asterisk22-devel`). Different sums: Asterisk refuses to load the module. Rebuild
after every Asterisk upgrade.

## Install
```
sudo modules/install.sh            # copies the .so, installs gs_presence.conf, loads the module
asterisk -rx "module reload res_pjsip_pidf_grandstream_body_supplement.so"   # after editing wording
```
