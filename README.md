# Instagram follow-back report

On the first launch, the app imports the bundled Instagram export ZIP into a local SQLite database (`instagram_sessions.sqlite3`). Later launches use the saved database, so the ZIP is only needed for the initial import. Your account classifications are stored separately for each session.

The page has five groups: **Unclassified**, **Want to follow**, **Don’t want to follow**, **Not found**, and **Will decide later**. Open the floating **Sessions** menu with **Ctrl+S** or the button in the upper-right corner. Click **Import ZIP** to add another export as its own session, choose a saved session from the dropdown, and rename the selected session. Existing `classifications.json` choices are copied into the first imported session.

When at least two exports are saved, **What changed?** compares their follower and following lists. Choose which export is earlier and later to see accounts gained or lost. Follower names are saved for exports imported after this feature was added; the bundled export can be filled from its ZIP automatically.

Use **Move to unclassified** to undo a classification. You can also classify the selected account from the profile preview area. Click a username to try loading its profile frame; profiles are loaded only when selected. The preview indicates whether the account appears in the imported followers list.

The profile preview has a note field for remembering why you followed an account. Notes are saved per account and per session on this computer.

The selected account’s profile preview also shows whether it appears in your exported followers list.

Use **Likes & saves** or **Ctrl+Shift+L** to browse liked posts, saved posts, saved-collection items, and story likes from each export. Search by creator, caption, or collection, and load more items as needed. Choose **Preview** to load a public post or reel embed inside the popup; Instagram stories remain link-only. Instagram controls whether a post can be embedded.

## Run it

From this folder, install Flask and start the app:

```powershell
py -m pip install -r requirements.txt
py app.py
```

Then open <http://127.0.0.1:5000> in your browser. The server listens on your own computer only. On the first launch, if the bundled archive filename changes, set `INSTAGRAM_ARCHIVE` to its ZIP path before starting the app. The SQLite database is stored beside `app.py`; set `INSTAGRAM_DATABASE` to change its location.

Instagram profile pages are not supported by Instagram's official post embed, so the app opens selected profiles through the **Open profile on Instagram** link instead of framing `instagram.com`. Instagram's official `blockquote.instagram-media` plus `embed.js` pattern is for individual public posts and reels, not account profile pages.
