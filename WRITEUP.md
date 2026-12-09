# Writeup

## Matching approach

I scraped all 35 Bellhaven communities: 34 from the directory, plus Bellhaven Meadows of Findlay, which only the homepage links to. I then matched them to the CRM on normalised street address, with "same name in the same city" as a fallback.

A name match alone never counts. The CRM has several lookalikes:
- An Amberly Manor in Colorado.
- "New Carlisle, OH" next to "Carlisle, PA".
- A Juniper Point "Union Square Senior Living" at a different street, with a different administrator.

When several accounts share one address, I keep one using this order:
1. Already under Bellhaven.
2. Revenue history.
3. The website's administrator is on file as a contact.
4. Number of contacts.
5. Name similarity.
6. Phone match.

Each other copy is marked with `duplicate_of_account` and set to Inactive. The billing SOP still wins here: a copy under another owner with revenue and AR is only linked with `chow_current_account`, never retired.

The billing SOP is checked whenever an account needs to move to a different parent:
- **Tiffin and Marietta** have revenue and outstanding AR. Each gets a new account under Bellhaven, and the old account only receives `chow_current_account`.
- **Lima and Findlay** have revenue but no AR, so they are re-parented directly.
- **Sandusky** is still under Bellhaven but is gone from the website. Millstone has an account at the same address, and Sandusky has AR, so it is linked to that existing Millstone account rather than re-parented.
- **Alliance and Coldwater** are not on the website and have no other owner on record. They go to Needs Review with a note, since I can't tell who owns them now.

Results from the first run:
- 16 homes already matched cleanly. 4 of those also had extra copies to retire: Port Clinton, Erie, Monroe and Owosso.
- 9 name, address or zip fixes.
- 4 re-parents.
- 2 SOP changes of ownership.
- 7 duplicates across Port Clinton, Erie, Kettering, Monroe and Owosso.
- 4 new locations.
- 1 move to Millstone.
- 2 accounts flagged Needs Review.

End state: all 29 proposals are approved and written to the CRM. A re-run after that proposes nothing: 35 website locations, 35 matched, 0 new proposals.

One decision changed after the demo. In the video I reject the Ashtabula fix (billing street "PO Box 517" to "3156 W Prospect Rd") to show the reject path, on the grounds that bills might still go to the PO Box. I then checked the record: it has no revenue history and no outstanding AR, so there is no billing dependency on the old address. I used Undo in the decision log and approved it, so the CRM matches the website. A rejected proposal is never re-proposed by later runs; Undo is the deliberate way back.

## How I used AI tools

I built this with AI coding assistants (Claude Code, and Codex at the start). I did not write the Python by hand. My part was deciding what the tool should do, checking its work, and making the calls.

- **Directing.** I gave the AI the brief and had it explore the website and the CRM API before writing any code. When the first review screen read like a developer tool, I had it rebuilt so each card says in plain English what is wrong, what will change, and shows the proof.
- **Checking.** I asked specifically whether the billing SOP was handled, and had every proposal re-checked against live CRM data. I had separate AI reviewers audit the code and the proposals without seeing each other's conclusions, and re-verify each finding before anything was changed. That found 13 real bugs, for example a half-finished change of ownership being created twice, and a duplicate with billing history being switched off.
- **Deciding.** Nothing was written to the CRM without my go-ahead. I approved the change of ownership and made the reject on camera myself, using the proof on each card and the CRM browser. The remaining proposals were approved as a batch, at my instruction, after every one had been re-checked against the live website and CRM. The end state was then checked again from scratch.
- **What I'd watch for.** The AI was confident even when it was wrong (it first listed the "which duplicate to keep" order backwards in one place), so I treated its output as a draft to verify, not an answer.

## What I'd build next

- **Hosted decision store and app.** Replace SQLite and the artifact with a hosted database and run the app behind sign-in, with a reviewer identity on every decision.
- **Phone sync.** 17 of the 31 matched homes have a CRM phone number different from the website (Tiffin and Marietta's new records take the website's number, so 15 remain after approval). I left phones out of scope because the brief asks about ownership, names and addresses, and I had no second source to say which number is right.
- **Contacts on retired copies.** For example, Tricia Lindqvist is still on the Owosso copy. The API has no merge, so the duplicate note names the contacts to move by hand.
- **Change-of-owner detection by administrator name.** Match the website's administrator names against contacts across all parents to catch sales sooner.
- **Daily alert for new pending items.** Post the count to Slack each day.
