# "Select that" / "Select <phrase>"

Requested by Owner, 2026-12-31.

## Problem

"Correct that" always works on the whole last dictation, and only while the cursor is still right after it. To fix one word you have to replace the whole sentence, and nothing dictated earlier can be corrected by voice.

## Solution

- **"Select that"**: select the last dictation in the document.
- **"Select <word or phrase>"**: select the nearest match before the cursor.
- **"Correct <word or phrase>"**, or "correct that" while text is selected: open the correction window on just the selection. The fix replaces the selection; a name or term is learned as today.
- Dictating with text selected replaces it, which apps already do on paste.

## Approach

1. **Within the last dictation (first version).** The client knows the text it pasted, so it can find the phrase in it and select it with arrow keys (Left to the phrase's end, Shift+Left over the phrase). No need to read the app. Same assumption as "correct that": the cursor hasn't moved.
2. **Anywhere in the document.** Use Windows UI Automation (`TextPattern`) to find and select text. Works in Word, browsers and most editors; fall back to (1) where unsupported. Pairs with the native Word integration goal.

## Watch out for

- "Select that" must be the whole utterance, like "correct that", and tolerate the punctuation Whisper adds.
- Several matches: Dragon numbers them and takes "choose 2". Nearest-first is enough to begin with.
- Slow web pages: wait for the target before restoring the clipboard (see `windows_injector.py`).

## Effort

Part 1 small to medium; part 2 medium to large.
