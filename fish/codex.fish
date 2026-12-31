function codex --description 'Codex с выбором чата в Konsole'
    if status is-interactive; and test (count $argv) -eq 0; and isatty stdin; and isatty stdout
        if set -q KONSOLE_VERSION; or set -q KONSOLE_DBUS_SESSION
            /usr/bin/python3 -I "$HOME/codex_chats.py"
            return $status
        end
    end
    command codex $argv
end
