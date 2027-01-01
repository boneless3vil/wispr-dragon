# Dictation box that opens itself in unsupported apps

Requested 2027-01-01. Builds on [the Windows floating dictation box](../windows-floating-dictation-box.md).

## Goal

When the focused app or web page can't take dictation directly, open the dictation box automatically. One checkbox in the box turns it on or off for that app or website, and the choice is remembered.

Dragon does this with "Use the Dictation Box for unsupported applications", which can also be set per application. Remembering individual **websites** is our addition.

## How it behaves

- The box shows one checkbox naming the place: **"Use this box on example.com"** or **"Use this box in Notepad"**.
- Opening automatically saves "on" for that place, so it opens there every time. That is the lock.
- Unticking it saves "off": the box closes and dictation is pasted directly again. Text still in the box is transferred first, or kept if that fails.
- While the box is off it isn't on screen, so the tray menu has the same checkbox for the current app or site. "Open dictation box" and a hotkey open it once without changing the setting.
- Settings lists every remembered place, with a way to remove it. Removing one returns it to automatic.

## Deciding that a place is unsupported

Checked in this order when recording starts:

1. A saved choice for the website, then for the app.
2. A short built-in list of known problem apps.
3. Nothing editable has focus, according to Windows UI Automation (UIA).
4. After a direct paste, if UIA can read the field: the text didn't arrive. Offer the box with the text already in it.

If UIA can't tell, paste directly as today. "Unknown" must not mean "unsupported", or the box would appear in apps that work.

## Recognizing the app or website

- **App:** program file name of the foreground window.
- **Website:** host name only, read from the browser's address bar through UIA. Not yet tested in Chrome, Edge or Firefox. If it can't be read, show only the app-wide checkbox.
- Choices stay in the client's own settings. Save host names only, never full addresses or page titles, and save nothing for private windows if they can be detected.

## Watch out for

- Remember the target window and field when recording starts, and return there to transfer. If the target has gone, keep the text and say so.
- Never open for password fields.
- Apps running as administrator refuse input from a normal program. The box can only offer "Copy".
- The box must not take focus when it opens by itself.

## Order of work

1. UIA helper: focused field, text near the cursor, app and website. Shared with cursor-aware pasting.
2. Box with Transfer, Copy and the checkbox, opened by hand.
3. Saved choices, tray checkbox and settings list.
4. Automatic opening, then the "text didn't arrive" check.

## Effort

Medium to large. Step 1 is shared with other planned features.
