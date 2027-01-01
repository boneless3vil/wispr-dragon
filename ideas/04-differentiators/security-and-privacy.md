# Security and privacy ideas

Written 2027-01-01. Ordered by how much risk each removes for the work involved.

## Today

- `--enable-tls` encrypts connections; clients trust the server by its fingerprint (1.2.0). Plain `ws://` still works, with a warning.
- Every device shares one API key. The Windows client stores it encrypted (1.2.0).
- Dictated text isn't logged at the normal log level, and is kept out of Windows clipboard history and cloud sync.

## Do first

1. **Encrypt every connection.** Done in 1.2.0.
2. **Paste only where you started speaking.** Done in 1.2.0, per window. Browser tabs in one window are not told apart.
3. **Terminal protection.** Done in 1.2.0: line breaks become spaces.
4. **Password fields.** Under discussion: dictating into them must stay possible. One option is to keep what is said out of learning and logs.
5. **Protect the saved API key.** Done on Windows in 1.2.0 (DPAPI). Left: macOS / Linux, and old copies in settings backups.

## Next

6. **One key per device**, which can be revoked singly. Designed in [multi-client-sessions](../multi-client-sessions.md).
7. **Slow down repeated wrong keys** and notify the owner. A wrong key is refused today, but attempts aren't limited.
8. **Blocked apps.** A list where dictation never works, such as a password manager or banking app.
9. **Private dictation.** A tray switch: nothing learned, nothing logged, no cloud engine. Extends [private-mode-no-cloud](private-mode-no-cloud.md).
10. **Stop listening when the PC locks or sleeps**, and after a set time in toggle mode.

## Later

11. **Learned-words privacy.** Review, expire or erase everything learned, and skip anything that looks like a card or ID number.
12. **Connection history.** Which device connected and when, never what was said.
13. **Signed installer and updates**, so a changed copy is detected.
14. **Voice check** ([speaker verification](../voiceprint-speaker-verification.md)). Useful against other people in the room, but a recording may fool it, so never use it as the only lock.

## For the project itself

15. **Check before every push** for names, email addresses, home folders, private server addresses and keys.
16. **Automatic alerts** for known problems in the libraries we use.
