<?php
// Test stand-in for /etc/freepbx.conf: just enough of FreePBX 17 for
// bin/pbx-ext.php (Core quick create / getDevice / delDevice /
// delUser, the Database PDO handle and astman). SQLite instead of MariaDB.

echo "FreePBX bootstrap noise that must not reach the JSON output\n";

class PbxStubCore
{
    private $db;

    public function __construct($db)
    {
        $this->db = $db;
    }

    public function getDevice($n)
    {
        $st = $this->db->prepare('SELECT * FROM devices WHERE id = ?');
        $st->execute([$n]);
        $row = $st->fetch(PDO::FETCH_ASSOC);
        return $row ? $row : [];
    }

    public function getUser($n)
    {
        $st = $this->db->prepare('SELECT * FROM users WHERE extension = ?');
        $st->execute([$n]);
        $row = $st->fetch(PDO::FETCH_ASSOC);
        return $row ? $row : false;
    }

    public function generateDefaultUserSettings($n, $name)
    {
        return ['name' => $name, 'outboundcid' => '', 'ringtimer' => 0, 'recording_in_external' => 'dontcare'];
    }

    // PBX_STUB_ADDUSER=ignore: addUser silently does nothing (still broken)
    public function addUser($n, $settings, $editmode = false)
    {
        file_put_contents(getenv('PBX_STUB_LOG'), "addUser $n recording=" . $settings['recording_in_external'] . "\n", FILE_APPEND);
        if (getenv('PBX_STUB_ADDUSER') === 'ignore') {
            return true;
        }
        $this->db->prepare('INSERT INTO users (extension, name) VALUES (?, ?)')
            ->execute([$n, $settings['name']]);
        return true;
    }

    public function processQuickCreate($tech, $n, $data)
    {
        foreach (['name', 'outboundcid', 'email', 'vm', 'um'] as $k) {
            if (!array_key_exists($k, $data)) {
                throw new Exception("undefined key $k");  // PHP 8.2 warning in real life
            }
        }
        if ($data['vm'] !== 'no' || $data['um'] !== 'no') {
            throw new Exception('voicemail/UCP hooks must stay off');
        }
        $this->db->prepare('INSERT INTO devices (id, tech, description) VALUES (?, ?, ?)')
            ->execute([$n, $tech, $data['name']]);
        // 2 Oct 2026 on the live box: device made, users row not (991361).
        // PBX_STUB_SKIP_USERS="991361,991362" reproduces it for those numbers.
        if (!in_array($n, explode(',', (string)getenv('PBX_STUB_SKIP_USERS')), true)) {
            $this->db->prepare('INSERT INTO users (extension, name) VALUES (?, ?)')
                ->execute([$n, $data['name']]);
        }
        $sip = ['secret' => $data['secret'], 'max_contacts' => '1',
                'callerid' => $data['name'] . ' <' . $n . '>',
                'message_context' => $data['message_context'], 'webrtc' => 'no'];
        foreach ($sip as $k => $v) {
            $this->db->prepare('INSERT INTO sip (id, keyword, data, flags) VALUES (?, ?, ?, 0)')
                ->execute([$n, $k, $v]);
        }
        file_put_contents(getenv('PBX_STUB_LOG'), "recording=" . $data['recording_in_external'] . "\n", FILE_APPEND);
        return ['status' => true, 'ext' => $n];
    }

    public function delDevice($n, $editmode = false)
    {
        $this->db->prepare('DELETE FROM devices WHERE id = ?')->execute([$n]);
        $this->db->prepare('DELETE FROM sip WHERE id = ?')->execute([$n]);
    }

    // PBX_STUB_DELUSER=ignore: delUser silently does nothing (as seen on
    // the WebRTC 99169 on 12 Oct 2026)
    public function delUser($n, $editmode = false)
    {
        if (getenv('PBX_STUB_DELUSER') === 'ignore') {
            return true;
        }
        $this->db->prepare('DELETE FROM users WHERE extension = ?')->execute([$n]);
    }
}

class PbxStubAstman
{
    public function database_put($family, $key, $value)
    {
        file_put_contents(getenv('PBX_STUB_LOG'), "astdb $family/$key=$value\n", FILE_APPEND);
        return true;
    }
}

class FreePBX
{
    public static function Create()
    {
        $o = new stdClass();
        $o->Database = new PDO('sqlite:' . getenv('PBX_STUB_DB'));
        $o->Database->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
        $o->Core = new PbxStubCore($o->Database);
        $o->astman = new PbxStubAstman();
        return $o;
    }
}
