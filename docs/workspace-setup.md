# Set up Harness Teams on a Mac

Use macOS 14 or later. The reader and the CLI are installed separately. Workspace setup requires Teams control protocol 1 with the workspace extension, available in CLI 0.0.7.dev17. An older compatible reader connection can still display teams and usage.

## Connect and choose a workspace

1. In **Connection** (⌘,), select a trusted local Harness installation. Suggested paths are only candidates. Use **Browse** to choose another executable. Verify its source with your installer before running it.
2. For an existing workspace, select the same **State directory** used by that installation. Blank uses the platform default. For a separate workspace use **Choose or create** and create a private folder outside Git. Harness stores its data under that folder. An empty list can mean you picked a new directory.
3. Choose **Check client**, compare the resolved path, version and team count, then **Connect**. Cancel preserves the previous connection. A failed check leaves your current selection in place.
4. For an update, first settle outstanding work with its original client. Use the original installer, open **Connection** and check the updated client. Reconnect rereads data. If the binary was replaced, select it explicitly. **Use previous client and workspace** recalls the previous path and state folder during this session. It cannot restore an overwritten installation or downgrade data.

Both folder pickers show the physical destination of a shortcut or symbolic link. Check that location before you connect or confirm a review. If a folder cannot be resolved, choose an existing, accessible directory again. A failed state selection requires an explicit choice before connecting, even to use the platform default. A failed checkout selection discards the earlier review. A pending write keeps its original receipt destination.

## Initialize a checkout

Choose **Workspace setup** in the workspace menu or find it with ⌘K. Select the root of an existing Git checkout you trust. New and linked worktrees have their own identities. Initialization does not create a repository. Codex trust applies to the exact folder. Reveal it in Finder, open it in the native client and review any prompt there. Choose **Refresh checkout** to see the recorded decision. A missing or unreadable decision is unverified. Setup neither grants access nor starts a seat.

Pick a built-in template or a private saved version. The picker lists the latest saved versions. For an older revision enter its positive version number before review. Check the client, state directory, checkout, exact reference, roles and managed file names before confirming. **Cancel review** discards the helper and its expiring review. **Initialize checkout** creates the reviewed files under `.harness` and registers the checkout. It does not stage changes. Modified or conflicting managed files require separate review. A configured checkout offers template saving instead of replacement.

To reuse a configuration, select the configured folder, enter a short library name using letters, digits, underscores or hyphens, then choose **Review template**. Check the portable assets for sensitive prose before saving. **Save version** adds a private revision. Earlier revisions remain available. There is no automatic undo for initialization or saving.

A saved reference such as `Grove@3` must fit in 128 ASCII characters, including the separator and revision digits. A 126-character name fits through revision 9. Use a shorter new name before revision 10. Setup checks the next revision again at confirmation. It examines up to 256 private template entries. At capacity use an existing name. If entries are omitted, setup shows a notice. Enter an exact saved reference to use a version missing from the picker. The CLI can still read longer names. Setup never removes old versions.

## Navigate and recover

Use ⌘K to search team names, inspect seats, find Usage, change the client or find help. Right-click a team for inspection. The sidebar and compact picker share one deployment selection. Read the disambiguating identifier when labels collide. **Team details** shows identity and refresh time. Refresh with ⌘R after changes. A missing deployment, seat or configuration requires deliberate selection. A refresh never confirms a proposal. Terminal reviews and permissions remain separate. See [Teams](teams.md).

| Observation | Next action |
| --- | --- |
| Missing client or incompatible handshake | Choose the trusted executable again. Retain the previous install until the new one works. |
| Loading, stale rows or offline | Cancel a setup read or close the view. Reconnect after checking the path. Cached labels cannot authorize actions. |
| Access denied or locked | Check folder ownership and allow the current writer to finish. Leave locks intact. |
| Expired review, changed files or different trust | Reread the original checkout and current state. Only prepare a new review when there is no unresolved operation. |
| Setup did not start | The matching helper refused the review before recording intent. Select **Refresh checkout** and review the new version and files. |
| Lost confirmation or pending result | Use **Check original receipt**. After a restart choose the same client, state folder and checkout, inspect the last receipt and verify the actual registration or library revision. Preserve any uncertain result for the original owner. Do not reissue the operation or remove receipt files. |

## Contract and verification

The app starts an owned helper on demand, negotiates the exact CLI version and workspace protocol, and sends framed JSON requests. Each response must match schema, operation and request ID. Setup reads have a 12 second deadline per reply, a 64 KiB frame limit and a 256-entry private template directory limit. Inspection returns summary data. Review returns file and role names without file bodies. Confirmation must match the checkout, session, current revision, policy observation, prior receipt and one-use ticket within 120 seconds. The backend records pending intent before effects and applied status after completion. Receipt lookup is read-only. The client closes unused reviews on dismissal. Only a matching conflict reply marked `not_started` with the original ticket and checkout identity permits a fresh review after refusal. Closing and reopening the sheet retains an uncertain ticket with its original client and state folder. **Check original receipt** always uses that original destination, even after switching Connection. A confirmed receipt ends the recovery sheet. Choose **Done**, verify the client and state directory in **Connection**, then reopen **Workspace setup**. Choose the checkout again and review the displayed destination before confirming any new change. A failed inspection leaves no usable selection. A missing receipt alone proves nothing. After quitting, the in-memory ticket is gone. Use the original workspace and verify the durable receipts with the original owner before any further change.

The [action register](desktop-actions.tsv) and [contracts](desktop-contracts.json) are a parity plan. Each stable key defines an installed case named `parity/<key>`. For each command compare a disposable CLI twin with the installed app, including missing and explicit options, rejected values, receipts and recovery. For each internal action exercise its owning flow, substitute a wrong binding and check that it cannot act. Keep actor-only callbacks out of operator menus. A planned case is not a GUI pass.

Run `python -I scripts/desktop_coverage.py --installed --export` using the wheel environment to inspect routes, defaults, aliases, typed fields and test cases. Source tests and the wheel check compare the reviewed [inventory lock](desktop-lock.json). To review drift, inspect the parser and changed interfaces, update the scenarios and mappings, then compare `--show-pins` with the lock before accepting changes. The vocabulary check highlights possible changes to unregistered internal commands. It cannot infer the semantics of new code.

For desktop acceptance use a separate test login or disposable Mac with a clean preference domain, isolated client and disposable Git fixtures. Check isolation before first launch. A temporary home alone may still load saved connection or window settings. If isolation cannot be verified, leave the app closed. Exercise empty state, setup and version reuse, denial, a missing executable, an interrupted read and a lost write receipt. Compare file contents, staged edits, registration and private versions. Test three separately registered teams and independently a root with two children. Reorder and remove selected items and verify both widths preserve identity. Check keyboard, pointer, VoiceOver, motion settings, large text, helper cleanup and resource use separately. Headless checks cover protocol behavior only.
