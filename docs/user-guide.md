# MusicBuddy user guide

MusicBuddy is the household's shared place for listening history,
recommendations, release calendar and lossless downloads into Plex. It works
alongside Plex, Plexamp and Music Assistant.

This guide is for household members and admins using the web app. For running
the server, see [operations.md](operations.md),
[deploy/README.md](../deploy/README.md) and [configuration.md](configuration.md).

Labels in backticks match the text shown in the app. A few symbols and accents
are written in plain ASCII here.

## Contents

- [Signing in](#signing-in)
- [Roles and permissions](#roles-and-permissions)
- [Getting around](#getting-around)
- [Home](#home)
- [Library](#library)
- [Downloads](#downloads)
- [Calendar](#calendar)
- [Stats](#stats)
- [Discover](#discover)
- [Jobs](#jobs)
- [Settings](#settings)
- [Users (admin)](#users-admin)
- [Admin tasks](#admin-tasks)
- [Troubleshooting](#troubleshooting)

## Signing in

1. Open the MusicBuddy URL in a browser.
2. On the `Sign in` page, choose `Continue with Plex`. The page explains: "Use
   your Plex account. It links your listening history to you."
3. Sign in to Plex and continue. MusicBuddy returns to Home.
4. If sign-in fails, the page shows `Sign-in failed` with the reason. Your Plex
   account must be allowed to sign in: either it is listed in the server's
   configuration (`PLEX_ADMIN_IDS` or `PLEX_MEMBER_IDS`) or an admin has
   granted your Plex login on `Users`. Ask an admin if it is not. Profiles are
   created by the daily Plex account sync, so a household member can appear on
   `Users` before they first sign in.

Before any Plex admin has signed in successfully, the page also shows `or
bootstrap admin` with `Username` and `Password` and a `Sign in` button. The
note reads "Only works until a Plex admin has signed in." The first successful
sign-in by a configured Plex admin disables it; Plex account sync does not. In
demo mode the note reads "Demo: use admin and any password."

To sign out, open `Profile` from the sidebar and choose `Sign out`. Profile
also shows your Plex picture (or initials), your name, role badge (`Admin` or
`Member`), `User #<id>` and the `Theme` picker.

## Roles and permissions

Every person signs in with their own Plex account. Admins are the numeric plex.tv
account IDs listed in `PLEX_ADMIN_IDS`; anyone else allowed to sign in (listed in
`PLEX_MEMBER_IDS` or granted login on `Users`) is a member. Plex account sync
also creates listening-only profiles that cannot sign in until granted login.

- **Admin**: sees everything, manages household members on the `Users` page,
  sees the admin sections on `Settings` (Plex, server settings), can import the
  library, confirm import matches, review tag differences and duplicates, and
  approve or reject requests on `Downloads` > `Approvals`.
- **Member**: sees their own listening, stats and recommendations plus the
  household views, can browse the shared library, search TIDAL, monitor
  artists, request downloads within quotas, and use `Settings` for their own
  account and listening setup. Admin-only pages show `Admins only`.

Two member settings on `Users` change what a member can do:

- **`Needs approval`**: when on, the member's adds wait for an admin before
  anything is monitored or downloaded. The app toasts `Waiting for admin
  approval`, the item shows `Needs approval`, and the request appears in
  `Downloads` > `Approvals`. Linking to an existing library artist and the
  chosen policy and release types apply only when an admin approves; rejecting
  changes nothing.
- **Weekly quotas**: `Artists per week` and `Downloads per week` (GB) limit how
  many artists a member can add and how much they can download each week.
  Leave a field blank for no limit. Admins have no approvals or quotas.

`Users` also controls member sign-in. Profiles created by Plex account sync
deny Plex login by default until an admin grants it; accounts listed in
`PLEX_ADMIN_IDS` or `PLEX_MEMBER_IDS` are configured outside `Users` and can
sign in regardless. Revoking sign-in signs the member out and clears their
stored Plex token, but keeps their profile, listening history and
recommendations. A grant lasts until you remove it, whether or not the person
still shares the Plex server. Profiles of people who stop sharing stay listed;
their discovery weight fades as they stop playing.

Household sharing: the library is shared. Now Playing and recent plays,
including names, tracks and times, are visible to everyone in the household;
`Settings` > `Listening` says so. Plex profile pictures are stored from each
person's Plex account and served by MusicBuddy itself, so your browser never
loads them from plex.tv. Any signed-in household member can view enabled
users' pictures, the same visibility as names; disabled users' pictures are
not served. Other people's pictures appear where the UI shows them (admins see
them on `Users`, now playing and approvals); members see initials for others.
A picture that fails or redirects away from plex.tv falls back to initials.

## Getting around

The sidebar groups pages into:

- **Listen**: `Home`, `Discover`, `Stats`.
- **Collection**: `Library`, `Calendar`, `Downloads`.
- **System**: `Jobs`, `Users` (admin only), `Settings`.

The browser tab icon matches the app logo and follows the browser's light or
dark setting.

The header has a notification bell with unread count, `Mark all read`, and the
empty message `You're all caught up` ("Downloads, new releases and failures
will show up here."). Your profile is at the bottom of the sidebar.

## Home

The Home page greets you by first name and shows what the household is doing.

- **Now playing**: plays currently active in Plexamp, Music Assistant or Plex,
  shared with the household. The main card shows `NOW PLAYING` or `PAUSED`,
  who is listening or paused, the device, the track and format (for example
  lossless `FLAC`). `Also listening` lists other active listeners underneath.
  When nothing is playing it shows `Nothing playing right now` and "When
  someone in the household plays music in Plexamp or Music Assistant, it shows
  up here." If the lookup fails it shows `Now playing is unavailable`.
- **Recently added**: albums that landed in Plex lately, with a count line
  such as "`<n>` albums landed in Plex lately". Empty state: `No albums yet`.
- **Download queue**: the current queue, "one at a time, lossless only". Empty
  state: `Queue is empty` with a `Search TIDAL` button.
- **Upcoming releases**: announced or upcoming releases from monitored artists.
  Empty state: `No upcoming releases` and "Monitor an artist and their
  announced releases are listed here."

Each section links to its full page (`Library`, `Downloads`, `Calendar`).

## Library

`Library` is everything in the shared Plex music library, plus wanted releases
and the review queue. The header shows `Import library` to admins and
`Search TIDAL` to everyone. `Library` opens on the `Artists` tab; the tabs are
`Artists`, `Albums`, `Wanted` and `Review` (with a count badge when there is
something to review). Use the `Filter library` box to narrow artists, albums or
wanted releases by title or artist; on `Artists` it searches the whole library
on the server, not just the rows already loaded.

The header no longer shows a loaded-item count. Above the active tab is a
whole-library overview from `GET /api/library/summary`; it counts the whole
library, never just the rows loaded so far. Each tab has its own numbers:

- **Artists overview**: `artists`, `monitored` and `with albums in your library`.
- **Albums overview**: `albums in your library`, `tracks` and `artists`, plus a
  release-kind breakdown such as `120 albums · 14 EPs · 3 singles` when there
  is more than one kind.
- **Wanted overview**: `wanted releases`, `monitored artists`, `queued`,
  `downloading` and `failed`; when there are upcoming releases it adds a line
  such as `3 upcoming releases` linking to the calendar. `wanted releases`
  matches the Wanted list; the status counts are independent buckets and can
  add up to more than that total.
- **Review overview**: `tracks to check`, the low-confidence import matches
  (`review.open`); the Review tab badge also includes metadata drift and
  duplicate counts for admins.

If the counts can't load, the overview shows `Library counts aren't available
right now.` instead of numbers.

- **Albums**: releases in Plex. The list loads 100 albums at a time as you
  scroll, with `Show more` and a count such as `Showing 100 of 150 albums`; if
  a later page fails, the loaded rows stay and `Couldn't load more albums`
  offers `Retry`. Album covers lazy-load as they scroll into view. Empty state:
  `Your library is empty`; with a filter that matches nothing: `No matching
  albums`.

Album covers come from artwork already in your library: a cover file such as
`cover.jpg` or `folder.jpg` (`front` or `album`, png/webp too, any case) in the
album folder, or the picture embedded in the audio files. MusicBuddy serves
these itself and never modifies library artwork on import; remote artwork is
fetched only for albums with no local artwork at all.
- **Artists**: artists grouped from the library or added from TIDAL. The list
  loads every matching artist in one request, with no paging, `Show more`
  button or loaded count; if the request fails, `Couldn't load artists` offers
  `Retry`. Row pictures lazy-load as they scroll into view over fixed-size
  initials. Each row shows the artist's cover (or initials), owned album count,
  `Monitor` or `Monitored` (or a badge), and on unlinked artists admins also
  see `Match on TIDAL` (on a narrow row, just a chain-link icon beside
  `Monitor`); opening an artist opens the artist page, and the monitor dialog
  lets you change the policy and release types.
  The note below says "Monitoring an artist adds their missing releases to
  `Wanted`." Empty state: `No artists yet` ("Artists are grouped from your
  library after the first import, or added from TIDAL."). A filter with no
  match shows `No matching artists` ("Try another name, or search TIDAL for
  them.").
- **Wanted**: releases from monitored artists that are not in the library
  yet. Columns are `Release`, `Type`, `Year` and `Status`. Statuses include
  `Missing`, `Queued` and `Downloading`; a missing release that TIDAL has can
  be queued with `Download`. Empty state: `Nothing wanted` and "Monitor an
  artist and the releases you don't have yet are listed here." A filter with
  no match shows `No matching releases`.
- **Review**: low-confidence import matches (all members), plus tag
  differences and duplicates for admins.

### Artist page

Open an artist from `Library` > `Artists`, or a library artist in global
search (Ctrl/Cmd+K). The page lives at `/library/artists/<id>` and has an `All
artists` link back. Its header shows the artist's name with a summary (for
example `2 albums in your library · 1 missing`), the monitor control and, when
TIDAL is available, `Open in TIDAL`.

- **About**: badges for `Monitored` or `Not monitored`, policy and release
  types, plus the TIDAL photo and bio (`Read more` and `Show less` for a long
  bio).
- **Popular on TIDAL**: up to 10 tracks; each opens TIDAL in a new tab.
- **Upcoming releases**: announced or upcoming releases counted from today in
  the server's configured time zone, with the date and status.
- **Missing from library**: wanted, queued, downloading or failed releases
  with their status (failed shows `Download failed`) and a `Download` button
  when TIDAL has them.
- **In your library**: owned albums; choosing one opens the album dialog.
- **Discography on TIDAL**: every release TIDAL lists with its library status.
  It loads lazily as it nears the viewport or choose `Show discography`, and
  can be filtered by release type.

An artist without a TIDAL link says "`<name>` isn't matched to a TIDAL artist
yet, so there's no photo, popular tracks or discography here." and offers
`Find on TIDAL`, which opens `Search TIDAL` with the name filled in. Admins
see `Match on TIDAL` instead of `Find on TIDAL` on the artist page and on
unlinked artists in `Library` > `Artists`, whether the artist is monitored or
not. Without the shared TIDAL download account, the TIDAL sections are hidden;
admins see a hint to link it in `Settings`, while members see no hint. If
TIDAL fails or is rate limited, `Couldn't load TIDAL details` or `Couldn't load the discography`
appears with `Try again` while the library sections still show. An unknown
artist shows `Artist not found` ("This artist isn't in the library") with
`Browse artists`.

Admins also get a `More actions for <name>` overflow menu in the header with
`Re-sync from TIDAL...`; it is available once the artist is linked and is not
needed to match the artist.

### Match on TIDAL (admin)

MusicBuddy can link unlinked library artists automatically; no re-import or
monitoring is needed. With the shared download account linked, it runs a
system job called `Match artists on TIDAL`: once at the initial check, about a
minute after an import adds artists, and in weekly retry passes. You can see
its runs on `Jobs`. It links only when the name matches exactly one TIDAL
artist, ignoring case and extra spaces but not punctuation, accents or
suffixes. If two TIDAL artists are called `The Echoes`, results look
incomplete (TIDAL shows up to 300), or other details conflict, it leaves the
artist for manual matching. This job changes no files or existing links,
doesn't activate artists or start downloads, and leaves monitoring alone.

Use `Match on TIDAL` to link an unlinked library artist to the right TIDAL
artist without changing the local artist. It opens an editable search
prefilled with the artist's name. Select a TIDAL artist, review its TIDAL ID
and album preview, then choose `Link artist`. The TIDAL name may differ from
the library name. If several library artists share the name, you choose the
one local row to link.

Matching keeps the existing local identity, files, albums, monitoring
settings, owner and listening history. It doesn't activate the artist, create a
new artist, use member quota or start immediate jobs; regular scheduling for
monitored artists continues. It needs the linked shared download account.
Linking succeeds only when neither the local artist nor the TIDAL artist is
already linked elsewhere; MusicBuddy doesn't replace or merge links and returns
a conflict instead. The dialog also reports a missing local or TIDAL artist, an
invalid TIDAL ID, or that no shared download account is linked. `Re-sync from
TIDAL...` is available once linked and isn't required to match. Members keep
`Find on TIDAL` and the Add/approval path; only an admin explicitly sets this
shared TIDAL link.

### Re-sync from TIDAL (admin)

Use `Re-sync from TIDAL...` when an artist's files are damaged or tagged wrong.
The dialog `Re-sync <name> from TIDAL?` says "Their albums in the library move
to the recycle folder, then download again from TIDAL. Use it when files are
damaged or tagged wrong." It checks TIDAL first (`Checking TIDAL for what would
download again...`) and shows:

- **Moves to the recycle folder**: the albums, tracks and known size, the
  recycle retention (configured days, default 14; with 0 days they are deleted
  at the next purge), and the album folder paths (up to 50, then `and N more
  folders`).
- **Downloads again from TIDAL**: the releases TIDAL has that match the
  artist's policy, grouped by release kind, with the policy name. Under
  `Future releases only` it notes that only releases after monitoring started
  download, with `Change monitoring`.
- **Albums that won't come back**: owned albums that aren't on TIDAL under the
  current policy, listed before you confirm.
- **Blockers**: `This can't run right now` lists what stops the re-sync, and
  the confirm button stays disabled. Blockers include an unlinked TIDAL artist
  or download account, downloads disabled, no matching releases, a release
  claimed by another artist, a download or sync in progress, nothing in the
  library to re-sync, and album folders that contain anything besides that
  album's tracks and allowed extra files. The only allowed extra files are
  `cover`, `folder`, `front` or `album` artwork images (`.jpg`, `.jpeg`,
  `.png`, `.webp`) and `.cue`, `.log`, `.m3u` or `.m3u8` files; other images,
  `.txt`, `.nfo`, other files and symlinks block it, and the message names the
  files to move before re-syncing. Shared artist folders or unsafe tracks also
  block it. Only one re-sync per artist can be queued, running or paused at a
  time.

If the artist isn't monitored, the dialog says re-syncing also starts
monitoring, so new releases download automatically. The note "Listening
history is kept. Plays re-attach to the tracks as each album finishes
downloading." explains that history survives the cleanup.

Choose `Re-sync N albums` (or `Re-sync`) to confirm with the previewed state.
The toast `Re-sync started` offers `View jobs`, and the job appears on `Jobs`
as `Re-sync <name> from TIDAL`. Only one confirm per artist goes through at a
time; a second concurrent confirm returns 409. If the preview changed before
you confirmed, the dialog refreshes; if the server refuses, `Couldn't start the
re-sync` shows the reason (for example `A sync for <name> is already in
progress. Wait for it to finish.` when another re-sync for the artist is
already queued, running or paused). A failed or cancelled re-sync cannot be
retried or resumed from `Jobs`: `Retry` and `Resume` return 409 `Start a new
re-sync from the artist page`, so start a new re-sync from the artist page. A
paused re-sync can still be resumed from `Jobs`. If TIDAL is busy, the dialog
says `TIDAL is busy right now. Try again in ...` or `TIDAL didn't answer
properly` with `Try again`.

Before the first move, the job re-checks the confirmed preview: the manifest
version, the artist's TIDAL link, every album, track path and file, and that
TIDAL still lists every release to download. If TIDAL is unreachable it waits
5 minutes and retries; if a release has disappeared it stops. It also reserves
those releases for the artist and stops if another artist has one. Nothing
moves if any check fails. Once any album has moved, a later album whose tracks
or files changed is skipped with a warning on the job and left in place; the
job still queues the confirmed downloads.

The job recycles each album folder, removes the albums and tracks from the
library, rescans Plex for the removed folders, and keeps listening history
(plays become unmatched until the albums download again and are re-matched).
The recycle purge keeps recycled copies from an unfinished re-sync until the
job ends. Cleanup goes first: queued downloads for the artist wait until it
finishes, and only a download that is running or mid-publish delays cleanup
(by 5 minutes). The job then queues downloads for the previewed releases
according to the policy (`Albums only` and `Albums and EPs` ignore release
types), as backfill jobs with no member quota; daily TIDAL caps and download
guards still apply even when Auto-download is off. A re-sync download fetches
exactly the confirmed TIDAL release (no edition substitution; it fails with
`TIDAL no longer offers this exact release` if TIDAL no longer has it) and
stays on the same artist, with a warning on the job if TIDAL now lists it under
another. It also fails with `Destination folder already has files; not
replacing` instead of overwriting a destination folder that already has files.
The job resumes after a restart without moving completed albums again. Before
the first move it fails without moving a folder if downloads were disabled, the
download account was unlinked, the artist was unmonitored, the policy or
release types changed, or an album, track path or folder file changed since the
preview (run the preview again); after the first move, a later changed album is
skipped with a warning and left in place. An active download or sync blocks the
preview.

### Import matches

When the library import is unsure about a file, it lands under `Import matches`
heading with the description "Files matched with low confidence during import.
Paste the right MusicBrainz ID to match them, ignore them, or move the file to
the recycle folder." Each row shows the best guess, a confidence badge such as
`87% match`, a `MusicBrainz ID or URL` field and a `Match` button, plus a
MusicBrainz lookup link. Members see the note "An admin confirms the match."

Admins also get `Ignore` and `Move to recycle`. `Ignore` keeps the file as it is
and stops flagging it; the hint reads "Ignore keeps the file as it is and stops
flagging it, even on a re-import." The toast says `Ignored <artist> · <title>;
the file stays as is`. `Match` and `Ignore` stick to that track when the same
file is re-imported.

`Move to recycle` looks up the current file each time the dialog opens
(`Looking up the file...`; on failure, `Couldn't find the file: <reason>` with
`Try again`) and then shows `Move this file to the recycle folder?` with the
track, its best guess and the file's path in the library folder, plus how long
it stays (the configured `Keep replaced files` days, default 14). Once the file
is shown, choose `Move file to recycle`; the file moves to the recycle folder,
leaves the library and this list, and listeners keep their plays. If the file
is swapped during the move, MusicBuddy restores it or leaves a recycle entry
marked `conflict` for manual review, and the track stays. You can restore it
manually from `.recycle` before purge.

Empty state: `Nothing to review` and "Files matched with low confidence during
import wait here for a quick check."

### Tag differences (admin)

`Tag differences` shows "Tags that differ from their source and weren't set to
fix themselves." Each row compares `Current` with `Proposed by <source>`
(MusicBrainz, TIDAL or Cover Art Archive) and offers `Apply` and `Dismiss`.
Admins can also use `Select all`, `Apply selected (N)` and `Show more`. Only
fields not set to fix themselves appear here. Empty state: `Tags match their
sources` and "When a tag drifts from MusicBrainz, TIDAL or the Cover Art
Archive and isn't set to fix itself, it waits here."

### Duplicates (admin)

`Duplicates` shows "The same recording in more than one edition, matched by
ISRC and MusicBrainz ID. Pick the copy to keep." Each group shows a copy count
badge, and each candidate copy is labelled `Recommended` or `Lossy` where
applicable. Pick a copy and choose `Keep selected` (or `Dismiss` to ignore the
group). The confirmation reads `Keep the <album> copy?` and explains that the
other copy or copies move to the recycle folder for the configured number of
days (default 14), then are deleted, and can be restored from there until
then. Buttons are `Cancel` and `Keep this copy`. Empty state: `No duplicates`
and "Each recording is in the library once. Copies found across editions show
up here."

### Search TIDAL

`Search TIDAL` opens a dialog that says "Monitor artists and download albums in
lossless FLAC." Type an `Artist or album` name. Results are grouped under
`Artists` and `Albums`; opening an artist shows `Albums by <name>` with `All
results` to go back. On an artist choose `Monitor` (or see the `Monitored`
badge). `Monitor` opens the Add dialog `Add <name>`, where you choose the policy
and release types up front (the same choices as the monitor dialog), then
choose `Add artist`. The name used to link the TIDAL artist to your library is
looked up from TIDAL itself, not taken from the browser. If several library
artists without a TIDAL ID share the name, the dialog shows a conflict; have
an admin select the intended local row and use `Match on TIDAL`. Adding an
artist whose name matches exactly one library artist with no TIDAL ID links to
that artist instead of creating a duplicate. On an album choose `Download`;
status badges show `Queued`, `Downloading` or `In library`. Admins can also
link an existing unlinked library artist directly with `Match on TIDAL` (see
[Artist page](#artist-page)).

Press Ctrl/Cmd+K to open global search. Its `Artists` group searches library
artists on the server (including artists past the first loaded page); choosing
one opens that artist's page. It also lists `TIDAL artists` that aren't
monitored yet, each marked `Add` or `In library`; choosing one opens the same
`Add <name>` dialog. This needs the shared TIDAL download account. Without it,
admins see the hint `Link the TIDAL download account in Settings to add new
artists` and members see no TIDAL section. Searching TIDAL from global search
shows `Searching TIDAL...` or `No new artists on TIDAL match "<query>".`

If the shared download account is not linked, the dialog shows `TIDAL isn't
linked yet`: admins see "Link the shared download account to search TIDAL and
download albums." with `Open Settings`; members see "Search and downloads
start once an admin links the shared TIDAL download account." The `Download`
button is disabled with the tooltip "An admin needs to link the shared download
account". The same condition shows a `Downloads are off` banner on `Downloads`.

### Monitor dialog

Choose the monitor control on an artist to open `Monitor <name>` (or
`Monitoring <name>`). The description reads "Missing releases that match go to
Wanted and download as soon as TIDAL has them."

- **Policy**: `All releases` ("Everything they have released and anything
  new."), `Albums only` ("Full-length albums, past and future."), `Albums and
  EPs` ("Albums and EPs, past and future."), `Future releases only` ("Skip the
  back catalog; only what comes out from now on.").
- **Release types**: `Album`, `EP`, `Single`, `Live`, `Compilation` and
  `Remix`. The note says "Album, EP and single are on by default." At least one
  type is required (`Pick at least one release type.`).

Buttons are `Stop monitoring` (when already monitored), `Cancel` and `Monitor`
or `Save`. The Add dialog (`Add <name>`) uses the same policy and release types
controls, with `Cancel` and `Add artist`; a 409 conflict appears in an alert
titled `Couldn't add <name>`.

### Import library (admin)

`Import library` scans the configured music folder and matches files to
MusicBrainz. Matches below the `Review threshold` (default 0.9) go to `Review`.
Oversized numeric tags (track and disc numbers, year) are ignored. Newly
created artists without a TIDAL link are picked up for automatic TIDAL
matching by the scheduler about once a minute. The job appears on `Jobs` and
can be paused or resumed there.

## Downloads

`Downloads` is "Lossless FLAC from TIDAL, tagged and filed into Plex. Paced to
stay under the daily caps." Tabs are `Queue`, `History`, `Failed` and, for
admins, `Approvals` (with a waiting count badge).

- **Queue**: requested albums and new releases waiting to download. Rows show
  status (including `Needs approval`, `Paused`, progress percentage) and
  warnings. Empty state: `Queue is empty`.
- **History**: finished downloads with when they reached Plex and an `In Plex`
  badge. Empty state: `No downloads yet` ("Finished downloads are listed here
  with when they reached Plex.").
- **Failed**: downloads that failed after retries, plus requests an admin
  turned down (`Rejected`) or that were cancelled (`Cancelled`), each with its
  reason and a `Retry` button. Empty state: `No failed downloads` ("If a
  download fails after its retries, or an admin turns a request down, it lands
  here with the reason.").
- **Approvals (admin)**: requests from members who need approval. Each row
  shows the request title, a kind badge (`Monitor artist` or the request type),
  the member and time, with `Reject` and `Approve` buttons. Empty state:
  `Nothing to approve` ("When a member who needs approval adds an album or
  artist, it waits here for you.").

## Calendar

`Calendar` shows "Announced and upcoming releases from monitored artists. They
download as soon as TIDAL has them." Switch between `Month`, `Week` and `List`
views, move with the previous and next controls, or jump to `Today`. Filters
are `Person`, `Artist` and `Release type`, with `Clear` when a filter is active.

- The `Person` filter offers `Everyone`, then member names for admins (your own
  name is marked "(you)") or `Just me` for members.
- `Artist` lists monitored artists; `Release type` lists `All types` and the
  release types.

Empty states: `No upcoming releases` ("Once you monitor artists, their
announced singles, EPs and albums are listed here.") or `No matching releases`
when filters exclude everything.

### Personal calendar link

Choose `Subscribe` to open `Subscribe to your calendar`: "Add your private link
to Apple Calendar, Google Calendar or Outlook as a subscription. Upcoming
releases you follow appear there and stay up to date."

- With no link yet, choose `Create link`. The new link appears once under
  `Your private link`: "Copy it now: it is only shown once. Anyone with this
  link can see your release calendar, so don't share it." Use `Copy calendar
  link` (the label becomes `Copied`); if copying fails the toast says "Couldn't
  copy. Select the link and copy it instead."
- When a link already exists the dialog shows `A link already exists` and "It
  is only shown once. Rotate to get a new one." Choose `Rotate link` to
  confirm `Rotate your calendar link?`: "You get a new private link. The old
  one stops working right away, so every calendar subscribed to it stops
  updating until you add the new link." Buttons are `Keep current link` and
  `Rotate link`.

The link is a private feed URL (`/calendar.ics?token=...`). If it was shared
by mistake, rotate it so the old URL stops working.

## Stats

`Stats` summarises listening for a person or the household. The description
reads "Your listening over `<range>`", "The household's listening over
`<range>`" or "`<Person>`'s listening over `<range>`".

- **Whose stats**: toggle `Me` or `Household`. Admins also have `One person...`
  to view one member.
- **Ranges**: `Week` (the last 7 days), `Month` (the last 30 days, the
  default), `Year` (the last 12 months), `All time`.
- **Cards**: `Plays`, `Time listened` and `New artists this month`, plus
  `Top artists`, `Top albums`, `Top tracks`, `Listening by hour`, `Listening
  by weekday` and `New this month`.
- **Recent listens**: "Every play MusicBuddy received, newest first." Each row
  shows the track and artist, an optional release, the person when viewing the
  household (`Unattributed` when no one is known), a client badge (`Plexamp`,
  `Plex`, `Music Assistant`, `Other player`), a source badge (for example
  `Plex webhook`, `Plex history`, `ListenBrainz API`, `ListenBrainz import`,
  `Last.fm import`) and an `Unmatched` badge when the play is not matched to a
  known recording yet.

Unmatched listens still count toward the stats. As the page notes: "Unmatched
listens count toward these stats already. They are matched to a recording in
the background, or stay as played if no match is found."

Empty states read `No listening history yet` or `No listens in <range>`, with
a `Set up listening` button to `Settings` > `Listening`; Recent listens shows
`No listens yet.`. Household stats and recent listens are shared with the
whole household.

## Discover

`Discover` recommends artists you do not own yet. The description depends on
the view: "Artists you don't own yet, picked from what you've been playing.",
"A blend of everyone's listening: artists the household doesn't own yet.", or
"Artists `<First>` doesn't own yet, picked from `<First>`'s listening."

Controls:

- Toggle `For you` or `Household`. Admins also get `One person...`.
- The status line shows `Updated <time ago>`, `Not worked out yet` or
  `Working out new picks...` while a refresh runs.
- `Hidden artists` (with a count) opens the list of skipped artists.
- `Refresh` (or `Refreshing...`) works out new picks now.

Each recommendation card shows the artist, `Score N`, genres, the explanation,
up to three top tracks (each opens TIDAL), source badges under `Picked using`
(ListenBrainz, Last.fm, TIDAL) and `Open in TIDAL`. Actions are:

- `Add & monitor`: add the artist to the library and start monitoring.
- `Grab one album`: download the artist's most popular album. If TIDAL has no
  full album yet, an alert says `No album to grab` - "TIDAL has no full album
  by `<name>` yet. Add & monitor to catch the next one."
- `Later`: hide the artist for 30 days (the toast says `hidden for 30 days`).
- `Not interested`: hide the artist from your picks for good.

`Later` and `Not interested` show an Undo toast and can be restored later. In
the one-person admin view the note reads "Viewing `<First>`'s picks. Later and
Not interested only apply to your own feeds." The `Hidden artists` dialog says
"Artists you skipped. Restore one to let it come back in your picks." and
offers `Restore` per artist; empty state `Nothing hidden.`.

Empty states: `No recommendations yet` ("Picks are worked out every night
from `<whose>` listening. Refresh to work them out now."), `Not enough
listening history` ("Discover needs more plays to go on. Picks show up once
`<whose>` history from Plex, Plexamp or an import builds up." with `Set up
listening`) and `You've hidden everything for now` ("Every pick here is
hidden. Restore an artist, or refresh for new picks.").

Two errors have their own alerts:

- If the shared TIDAL download account is not linked, adding or grabbing shows
  the server's message (`TIDAL isn't connected, so albums can't be grabbed
  yet.`) with `Open settings` for admins.
- If an artist matches two different library entries, the alert is titled
  `Can't grab <name> yet` and says "This artist matches two different library
  entries. An admin needs to fix them before it can be added."

### How scores and explanations work

- Picks start from your recent listening (the last 90 days, weighted so newer
  plays matter more with a 30-day half-life) and your personal TIDAL favorites
  when you have linked your own TIDAL account. The household feed blends
  everyone's listening so each person has equal weight.
- Similar artists come from ListenBrainz Labs (the main source), Last.fm and
  TIDAL. The results are merged; artists you already own, already monitor or
  have hidden are excluded. The ListenBrainz Labs algorithm name and response
  shape are unverified and configurable on the server; TIDAL similar artists
  have no similarity score, so the server derives one from list position.
- The 0 to 100 score grows with how much you (or the household) play similar
  artists, is boosted when more than one source agrees, and is damped for very
  popular artists. The scoring weights (source weights, half-life, window,
  seeds, agreement and damping) can be changed by an admin at `Settings` >
  `Advanced` > `Discovery tuning` (see
  [Server settings](#server-settings-admin)).
- The explanation names the strongest one or two starting artists, for example
  "Because you played `<artist>` (`<n>` plays) and `<artist>`" or "Because
  `<artist>` is in your TIDAL favorites" (household picks say "Because the
  household played ...").

### Auto-add settings

`Settings` > `Discovery` lets each person set what gets added automatically.
The section says "Let your strongest recommendations add themselves. Picks you
add by hand from Discover aren't counted."

- `Auto-add strong picks`: "Your best recommendations join the library on
  their own, starting with their most popular album. They're monitored fully
  if you keep playing them." An auto-added artist starts with its most popular
  album; once you have played that artist enough times after the add (5 plays
  by default), it is monitored fully.
- `Minimum score`: a 0 to 100 slider. Auto-add only takes picks at or above
  this score. The hint describes the level ("Only the very strongest matches.",
  "Strong matches only.", "Good matches and up." or "Almost anything that comes
  up.").
- `Weekly cap`: at most this many automatic adds a week, 0 to 20. `Auto-added
  this week` shows `X of Y` progress.
- If the member needs approval, an alert says "An admin approves your adds" and
  "Auto-adds and adds from Discover wait in the approval queue before anything
  is monitored or downloaded."
- Choose `Save` to apply changes.

Admins can open `Discovery` on a row of the `Users` page to edit that person's
auto-add settings in the dialog `Discovery for <name>`.

## Jobs

`Jobs` lists "Background work: imports, downloads, syncs and clean-up. Pause,
resume, retry or cancel as needed." Jobs include imports, downloads, admin
re-syncs, the system metadata job `Match artists on TIDAL` and scheduled work,
with status (`Queued`, `Paused`, `Waiting for approval`,
`Failed`, `Cancelled`, `Rejected`, `Done`), progress percentage while running,
`Attempts`, errors, and actions such as Pause, Resume, Retry and Cancel.
Empty state: `No jobs yet` ("Imports, downloads and scheduled work show up
here with their progress and errors."). Admins also get an `Import library`
button here.

The list shows 25 jobs per page with `Previous` and `Next`, and a range line
such as `1-25 of 60`. Use the `Job type` filter (`All types` or one type) to
narrow the list; a type with no jobs shows "Nothing of this type is listed
right now. Older jobs may have been cleaned up." The first warning shows
inline; when a job has more, `Show N more` expands them and `Hide` collapses
them. Open a job to see its attempts oldest first, with start time, duration,
status and error; a retry starts the attempt count over, clears that job's
previous warnings while keeping its other state so warnings reflect the new
attempt, and the list marks `Attempt count restarted`.

The scheduler keeps the latest 1000 finished (`Done` or `Cancelled`) jobs
across all users and prunes older ones by finish time in batches at most every
10 minutes; their attempts are removed with them. Cancelled downloads are
always kept because they may be needed to recover partially replaced albums.
Failed, rejected, active, waiting-approval and recovery jobs are also kept.
`Downloads` > `History` and the job metrics reflect the retained jobs.

If downloads are off because no shared TIDAL download account is linked, the
page notes: "Download jobs wait until a TIDAL download account is linked in
Settings."

Admins also see the limits panel and schedules table:

- **Today**: daily cap meters for `Tracks` and `Data` ("Daily caps keep
  downloads looking like normal listening.").
- **Providers**: TIDAL, MusicBrainz, Last.fm and Plex rate-limit state after
  repeated HTTP 429 answers. Each shows `OK` or a `Paused` badge with the time
  left, and a count of consecutive HTTP 429 responses when any.
- **Guards**: what can hold downloads back. `Quiet hours` shows `Active now` or
  `Not now`; `Disk space` shows `OK` or `Low, paused`; `Queue depth` shows the
  number waiting. `Change in Settings` links to the quiet hours setting.
- **Schedules**: a table of job, cron schedule, last run (`Never` when none)
  and next run.

## Settings

`Settings` holds "Preferences for your account and this MusicBuddy server."
Cards appear in this order: Appearance, TIDAL, Listening, Discovery, Plex
(admin), Library, server sections and Advanced (admin), Account, About.

### Appearance

`Appearance` says "Saved to your account, so it follows you to every device."
The `Theme` row says "System follows your device's light or dark setting."
Ten themes are grouped in the picker:

- **MusicBuddy**: `System`, `Light`, `Dark`.
- **Tokyo Night**: `Night`, `Storm`, `Day`.
- **Catppuccin**: `Latte`, `Frappe`, `Macchiato`, `Mocha`.

The same picker is on `Profile`.

### TIDAL

`TIDAL` says "Link your own account for discovery. The household shares one
download account for search and downloads."

- **`Your TIDAL account`**: "Your own favorites, used only for discovery
  recommendations. It never powers search or downloads." Shows `Linked` or
  `Not linked` with `Connect` or `Unlink`. This is optional for every person.
- **`Shared download account`**: for admins, "Powers TIDAL search and lossless
  downloads for the whole household." Members see "Powers TIDAL search and
  lossless downloads for the household. An admin links it." Admins link it with
  `Connect`, sign in to TIDAL in a new tab with `Sign in to TIDAL with the
  shared account`, then paste the address TIDAL ends on and choose `Finish
  linking` (or `Cancel`). Use `Unlink` to disconnect it.
- If TIDAL client settings are missing on the server, the card says "TIDAL
  isn't configured on this server yet. Add its client settings to the server
  configuration, then link accounts here."

### Listening

`Listening` covers "How your plays reach MusicBuddy, where they go next, and
your older history." It notes: "Everyone in your household can see what you're
playing right now and your recent plays in the household stats."

**Music Assistant**: "Music Assistant sends your plays here through its
ListenBrainz scrobbler. Everyone uses their own token, so plays count for the
right person."

1. Choose `Create token` (or `Rotate token` when a token exists; rotating
   invalidates the old token right away). The status badge shows `Token active`
   or `No token`.
2. Copy the token from `Your token`: "Copy it now: it is only shown once.
   Anyone with this token can add plays to your history."
3. Follow the steps shown in the card:
   1. "In Music Assistant (2.8 or later), open Settings, then add or open the
      ListenBrainz scrobbler."
   2. "Turn on the custom URL and paste the address below."
   3. "Paste your token as the user token, then save."
   4. "Play something: it shows up on Home and in Stats."
4. The `Custom URL` field has its own copy button.

**Forward your plays**: "Optional. MusicBuddy keeps every play either way."

- **Last.fm**: "Scrobble your plays to your own Last.fm profile." Choose
  `Connect` and approve access on Last.fm; the page returns to Settings and
  shows `Linked as <username>`. Use `Unlink` to stop. If the server has no
  Last.fm API credentials, the row says "Not available yet: an admin needs to
  add Last.fm API credentials to the server configuration."
- **ListenBrainz**: "Submit your plays to your own ListenBrainz profile too."
  Paste a token from your ListenBrainz settings page into `ListenBrainz user
  token` and choose `Link ListenBrainz`. If the token is rejected, the error
  says "ListenBrainz didn't accept that token. Copy it again from your
  ListenBrainz settings." Once linked, the row says "Your plays are also
  submitted to your ListenBrainz profile." and offers `Unlink`.

**Import history**: "Bring in plays from before MusicBuddy. Duplicates are
skipped, so importing twice is safe."

- `Format`: `ListenBrainz export (.zip)` or `Last.fm scrobbles (.csv)`.
- `File`: up to 200 MiB per file. A larger file shows "That file is over 200
  MiB. Split the export and upload the parts."
- Choose `Upload and import`. Progress shows `Import started` / `Waiting for
  the job to start...`, then `Queued N%`, `Importing N%`, `Done` or `Failed`.
  You can leave the page while it runs; the note says "Your history is in.
  Stats include it now." when done. The job also appears on `Jobs`.

### Discovery

See [Auto-add settings](#auto-add-settings) under Discover.

### Plex (admin)

`Plex` says "Plays from Plex and Plexamp, and who each Plex account belongs
to."

- **Webhook**: "Plex tells MusicBuddy what everyone plays, as it happens.
  Webhooks need Plex Pass on the server owner's account and cover shared users
  too." `Create webhook URL` makes a URL shown once; copy it into Plex Web as
  the server owner under Settings > Webhooks (`Add Webhook`). Status badge is
  `Active` or `Not set up`. `Rotate URL` replaces it and stops the old one
  working right away. See [Plex webhook and account mapping](#plex-webhook-and-account-mapping).
- **Accounts**: "Plex reports a server-local account with each play. Pick who
  each one is; their unattributed plays move to that person." The table lists
  `Plex account` (with `Server account <id>`), `Member` (`Nobody` or a
  household member) and `Unattributed plays`. The scheduled `Plex accounts
  sync` fills the table from Plex Home and server-shared users plus the
  verified server owner, linking server accounts to numeric Plex account IDs,
  and provisions listening profiles on `Users`. It matches server-local
  accounts to plex.tv identities by unique name or username; ambiguous names
  stay unmapped with a job warning. It keeps manual `Member` picks and
  `Nobody` resets; manual mappings win and are kept. Because profiles are
  auto-created, a unique but wrong name match attributes plays to that profile
  until an admin corrects it here. Guest account 0 is never auto-mapped, but
  an admin may map it manually and that mapping is preserved. Existing
  unambiguous mappings attribute earlier plays to the right person. Empty
  message: "No Plex accounts yet. They appear after the first play arrives
  through the webhook."

### Library

`Library` says "Your Plex music folder, downloads and the work behind them."
It links to `Open review`, `Open downloads` and `Open jobs`, and admins get
`Import` ("Scan the music folder and match files to MusicBrainz. Unsure
matches go to Review.").

### Server settings (admin)

Admins also see these sections. Each section saves on its own; invalid fields
show `Fix the highlighted field to save.` (or "fields" in plural) and a
`Reset` button restores the section's saved values. The `Advanced` cards start
collapsed and use `Reset to defaults` and `Undo changes` (described below).

**Downloads & quality**: "What downloads automatically, in which quality, and
how much per day."

- `Download new releases automatically`: monitored artists' new releases
  download as soon as TIDAL has them.
- `Standard editions only`: skip deluxe, expanded and anniversary editions
  when the standard one exists.
- `Allow lossy fallback`: accept AAC when no lossless copy exists; off keeps
  the library FLAC only.
- `Parallel downloads`: 1 or 2.
- `Bandwidth limit` (MB/s): 0 means no limit (default 20).
- `Daily track cap` (tracks; default 500) and `Daily data cap` (GB; default
  25).
- `Pause below free disk` (%): default 10.
- `Keep replaced files` (days): days in the recycle bin before they are
  purged; default 14.
- `Review threshold`: import matches below this confidence (0.5 to 1) go to
  Review; default 0.9.

**Rate limits**: "Requests per second per provider, and random pauses between
downloads so traffic looks like listening." Fields: `MusicBrainz` (at most 1
per second; default 1), `Last.fm` (default 1), `TIDAL` (default 2), `TIDAL
burst` (requests allowed back to back; default 5), `Pause between tracks`
(default 2 to 8 seconds) and `Pause between albums` (default 30 to 90
seconds).

**Quiet hours & time zone**: "No downloads start during quiet hours.
Schedules and daily caps follow this time zone." `Quiet hours` pauses new
downloads overnight or while the household streams, with `From` and `Until`
times. `Time zone` takes an IANA name such as `Europe/Berlin` or
`America/New_York` (default `UTC`). Quiet hours are off by default.

**Schedules**: "When background jobs run, as five-field cron expressions
(minute hour day month weekday)." Each job shows `Next run <time>` or "Not a
valid schedule yet". Defaults:

| Schedule | Default |
| --- | --- |
| Plex poll | `*/10 * * * *` |
| Plex accounts sync | `15 3 * * *` |
| Plex library map | `45 3 * * *` |
| Release check | `0 */6 * * *` |
| Discovery | `0 3 * * *` |
| Discography sync | `0 2 * * *` |
| Metadata verify | `0 4 * * *` |
| Quality scan | `0 5 * * 0` |
| Link health | `0 * * * *` |
| Recycle purge | `30 4 * * *` |
| Listen match | `*/30 * * * *` |

**Notifications**: "Send downloads, new releases and failures through Apprise
(Discord, email, ntfy, Pushover and more)."

- `Saved URLs` lists the masked schemes (`scheme://***`), with `Send test` and
  `Remove all`. With none saved the note says "None yet. Notifications only
  show in the app."
- Enter one URL per line in `Apprise URLs` (or `Replace with` when URLs
  already exist). URLs are write-only: once saved they are never shown again,
  and saving replaces the whole list.

**Singles policy**: "What happens to singles once their album arrives."

- `Replace singles with the album` (default): when an album includes earlier
  singles, the singles move to the recycle bin.
- `Keep both`: singles stay next to the album that contains them.

**Advanced (admin)**: "Fine-tuning for metadata, library upkeep and
recommendations. Each card has a Reset to defaults."

The `Advanced` cards start collapsed. Choose `Show` to open a card (the button
becomes `Hide`). Each has `Reset to defaults`, `Undo changes` while there are
unsaved edits, and `Save <card name>` (for example `Save metadata`).

**Metadata**: "Where tags come from, which ones fix themselves, and how often
the library is checked."

- **Sources of truth**: "Fixed by the server: each kind of tag comes from one
  provider." IDs and release structure come from MusicBrainz; availability,
  quality and explicit flag come from TIDAL.
- **Artwork sources**: "Tried from the top; turn one off to skip it. At least
  one stays on." Default order is TIDAL, then Cover Art Archive. Each source
  has a checkbox to turn it on or off, plus up and down buttons to change the
  order.
- **Fix automatically**: "Checked tags are corrected in place. The rest wait in
  Library > Review." Checkboxes:
  - `IDs` (default on): "MusicBrainz and ISRC identifiers in the tags."
  - `Explicit flag` (default on): "The explicit marker, as TIDAL reports it."
  - `Artwork` (default on): "Embedded and folder cover art, from the sources
    below."
  - `Titles` (default off): "Album and track titles, as MusicBrainz spells
    them."
  - `Track numbers` (default off): "Disc and track numbering from the
    MusicBrainz release."
- `Verify every` (nights, default 7, minimum 1): "The whole library is
  re-checked against its sources once over this many nights."

**Library maintenance**: "What happens to duplicate copies and to albums TIDAL
has in better quality."

- **Duplicates**: "The same recording found in more than one edition."
  - `Ask in Review` (default): "Each duplicate group waits in Library > Review
    for you to pick a copy."
  - `Keep the best copy`: "The best-quality copy stays; the others go to the
    recycle folder."
- `Quality upgrades` (default on): "The quality scan queues a better version
  when TIDAL has one."

**Discovery tuning**: "How recommendations are scored. The defaults suit most
households."

- **Source weights**: "How much each provider's similar artists count. 0
  ignores one." Fields: `ListenBrainz weight` (default 1), `Last.fm weight`
  (default 0.8) and `TIDAL weight` (default 0.6).
- `Play half-life` (days, default 30): "A play counts half as much as a new one
  after this long."
- `Listening window` (days, default 90): "Only plays from this many recent days
  pick seed artists."
- `Seed artists` (default 25): "At most this many of each person's artists seed
  their feed."
- `Favorite weight` (0 to 1, default 0.5): "How much a TIDAL favorite counts as
  a seed, from 0 to 1."
- `Agreement boost` (default 0.25): "Extra score for each additional source
  that suggests the same artist."
- `Popularity damping` (default 0.3): "How strongly very popular artists are
  held back. 0 turns it off."
- `Popularity pivot` (listeners, default 100000): "Damping starts above this
  many listeners."
- `Snooze length` (days, default 30): "How long Later hides an artist from the
  feed."
- `Plays to keep` (default 5): "An auto-added artist is kept after this many
  plays."
- `Similar-artist cache` (days, default 7): "How long provider answers are
  reused before asking again."
- `Feed size` (artists, default 50): "At most this many recommendations in each
  feed."

### Account and About

- **Account**: shows your name and `Signed in as <role>`, with `Open profile`.
  Admins also see `Household members` and `Manage users`.
- **About**: shows `Version`, `Mode` (`Production`, or the `Demo` sample data
  badge in demo mode) and `API documentation` (`/api/docs`; in demo mode it
  says `Served by the backend`).

## Users (admin)

`Users` lists "Everyone in the household: people who sign in with their own
Plex account, and listening profiles from Plex account sync." The note says:
"Members who need approval send their adds to Downloads > Approvals. Weekly
quotas count artists added and GB downloaded; leave blank for no limit.
Discovery sets each person's auto-add rules." A second note explains: "Plex
account sync adds a listening profile for everyone on your Plex server, even if
they never sign in here. Profiles are listening only until you grant login,
which gives member access. Numbers next to names are plex.tv account IDs."

Each row shows the member's Plex picture (or initials), their name, `Admin` or
`Member` badge, `Theme: <name>` (not on listening-only profiles), and for
members:

- `Needs approval` switch.
- `Artists per week` and `Downloads per week` (GB), with placeholder `No
  limit`. Errors: "Enter a whole number, or leave blank for no limit." and
  "Enter a number of GB, or leave blank for no limit."
- `Discovery` button to edit their auto-add settings.
- Plex sign-in access. Profiles come from Plex account sync, including for
  people who have not signed in yet. The badge shows `Listening only` (login
  denied by default), `Can sign in` (explicit admin grant), `Set by config`
  (listed in `PLEX_ADMIN_IDS` or `PLEX_MEMBER_IDS`; tooltip "Sign-in comes
  from PLEX_ADMIN_IDS or PLEX_MEMBER_IDS on the server. Change it there.") or
  `Bootstrap` (the local bootstrap admin). Listening-only profiles have a
  `Grant login` button; granted profiles have `Revoke login`, which opens
  `Revoke login for <name>?` ("They are signed out on every device right away
  and can no longer sign in. Their listening history, profile and
  recommendations stay, and you can grant login again later.") with `Keep
  access` and `Revoke login`. Configured accounts and the bootstrap admin are
  managed outside `Users`, and only `PLEX_ADMIN_IDS` grants `Admin`. Revoking
  signs the member out everywhere and clears their stored Plex token, but keeps
  their profile, listening history and recommendations. A grant lasts until
  you revoke it, whether or not they still share the Plex server. Profiles of
  people who stop sharing stay listed; their discovery weight fades as they
  stop playing.

Admins show "Admins have no approvals or quotas." Non-admins who open `Users`
see `Admins only`. Empty state: `No users yet` ("Plex account sync adds a
listening profile for each person on your Plex server. Grant a profile login
here to let them sign in.").

## Admin tasks

### Link the shared TIDAL download account

`Settings` > `TIDAL` > `Shared download account` > `Connect`. Sign in to TIDAL
in the new tab with the shared account, paste the address TIDAL ends on, and
choose `Finish linking`. Until this is done: `Search TIDAL` and downloads are
off (`Downloads are off`), download jobs wait, and release availability checks
report that the TIDAL download account is unavailable. Members can still link
their own TIDAL account for favorites.

### Plex webhook and account mapping

1. `Settings` > `Plex` > `Create webhook URL`. Copy the URL while it is shown
   (it is only shown once).
2. In Plex Web, sign in as the server owner, open Settings, then Webhooks,
   choose `Add Webhook`, paste the URL and save. Plex Pass is required on the
   server owner's account; shared users are covered.
3. `Settings` > `Plex` > `Accounts` lists each Plex server-local account. The
   daily `Plex accounts sync` links them automatically: owner server account 1
   to the verified server owner, other server accounts to the one Plex Home or
   server-shared user with that name or username. Existing unambiguous links
   attribute earlier plays to that person. You can still pick a household
   member under `Member` (manual picks win and are kept by later syncs), or
   choose `Nobody` to clear a link. Because profiles are auto-created, a
   unique but wrong name match attributes plays to that profile until you
   correct the `Member` here; manual picks win and are preserved. If several
   Plex users share a name, sync leaves that server account unmapped and adds
   a warning on `Jobs`; pick the member manually.
4. If Plex sends plays as account 0 (usually while guest access is on), the
   `Some plays arrive without an account` warning appears. MusicBuddy never
   auto-maps account 0, so those plays stay unattributed until an admin picks
   a member under `Member`; that manual mapping is preserved. Turn off guest
   access in Plex under Settings > Users & Sharing, and make sure each person
   plays from their own Plex Home user, not a shared one.
5. `Rotate URL` gives a new webhook URL; the old one stops working right away,
   so update Plex Webhooks at the same time.

### Approvals

Open `Downloads` > `Approvals` to approve or reject pending requests from
members with `Needs approval` on. Approved requests continue (monitor the
artist or queue the download) and apply linking to an existing library artist
plus the chosen policy and release types. Rejecting changes nothing; rejected
download requests appear on `Downloads` > `Failed` as `Rejected`.

### Quotas and limits

- Per member: `Users` > `Artists per week` and `Downloads per week` (GB). Leave
  blank for no limit. Quotas reset weekly and count artists added and GB
  downloaded. Members see the server's reason when a quota is reached.
- Server-wide: `Settings` > `Downloads & quality` (daily track and data caps,
  bandwidth, parallel downloads, disk-pause threshold, recycle days, review
  threshold), `Settings` > `Rate limits` (per-provider rates and pauses), and
  `Settings` > `Quiet hours & time zone`. Admins can watch today's usage,
  provider backoff and guards on `Jobs`.

### Schedules

`Settings` > `Schedules` edits the cron expression for each background job
(see the default table in [Settings](#server-settings-admin)). `Jobs` shows the
same schedules in a table with last and next run. Every job key has a default
and can be changed; times follow the configured time zone.

### Notifications (Apprise)

`Settings` > `Notifications`: paste one or more Apprise URLs (for example
`discord://webhook_id/webhook_token` or `ntfy://topic`), one per line, and
save. Save replaces the whole list; URLs are write-only and later shown only as
`scheme://***`. Use `Send test` to deliver a test notification, and `Remove
all` to clear URLs. Without Apprise URLs, notifications only appear in the app
(header bell). Notifications include new releases, downloads, download
failures, provider pauses, link failures and the Plex account-0 warning;
provider, link and TIDAL-unlinked notices are shown to admins.

### Recycle folder

Removed or replaced music files (for example singles replaced by their album,
duplicate copies you choose not to keep, or a file you recycle from `Library` >
`Review`) move to the `.recycle` folder inside the shared music library. They
stay there for `Keep replaced files` days (default 14) and the `Recycle purge`
job deletes older entries; recycled copies from an unfinished re-sync are kept
until that re-sync job ends. Until then you can restore a file manually from
the recycle folder; there is no Restore button. The recycle folder uses file
locking, so the library share needs working POSIX locks (NFSv4 or similar).

### Metadata authority and autofix

Metadata checks run on the `Metadata verify` schedule. Admins configure them
at `Settings` > `Advanced` > `Metadata` (see
[Server settings](#server-settings-admin)). Defaults are:

- **Authority**: IDs, structure and track data come from MusicBrainz;
  availability, quality and explicit flags come from TIDAL; artwork tries
  TIDAL, then Cover Art Archive. The MusicBrainz and TIDAL authority fields are
  fixed in the UI; artwork sources can be reordered or turned off.
- **Autofix**: IDs, explicit flags and artwork are fixed automatically when
  they drift from the source. Other differences (titles and track numbers)
  wait for an admin in `Library` > `Review` > `Tag differences`. Which fields
  fix themselves is set with the `Fix automatically` checkboxes.
- **Verify every**: the library is re-checked over this many nights (default
  7); drift is not reported until it has persisted that many nights.
- **Duplicates policy** defaults to `Ask in Review` (duplicates wait in
  `Review`), and `Quality upgrades` is enabled by default. Both are set at
  `Settings` > `Advanced` > `Library maintenance`.

## Troubleshooting

### Downloads are off or TIDAL is paused (rate limit)

- `Downloads are off` or `TIDAL isn't linked yet` means the shared download
  account is not linked: `Settings` > `TIDAL` > `Shared download account`.
- `Jobs` > `Providers` shows `Paused` with the time left when TIDAL is backed
  off. A single HTTP 429 backs off from 60 seconds, doubling up to 1 hour. If
  TIDAL returns 3 consecutive 429 answers, the provider pauses for 6 hours and
  admins get the notification `TIDAL paused after repeated 429s`. While
  paused, the app may also say `TIDAL is paused until <time>`.
- Wait for the pause to end. To reduce repeat hits, lower `TIDAL` requests per
  second or `TIDAL burst`, raise the pauses between tracks or albums, or lower
  the daily caps in `Settings`.
- A quick TIDAL lookup (catalog search, artist TIDAL details or a re-sync
  preview) can say `TIDAL is busy right now. Try again in ...` when the shared
  limiter cannot give the web request a slot within about 5 seconds. Wait for
  the shown time and choose `Try again`; this does not pause downloads.
- If the TIDAL download account shows `Not linked` or downloads keep failing
  after the pause ends, re-link the shared account.

### Links are down

The `Link health` job checks the TIDAL download account and Plex server
connection and notifies admins with `TIDAL link failed` or `Plex link failed`
(at most once per day per link). On the server, `musicbuddy_link_up` drops to 0
when the shared TIDAL download account is not linked or no Plex webhook URL
exists. Fix by linking the account or creating the webhook URL in `Settings`,
and check the server logs for TIDAL or Plex connectivity errors.

### A play was not counted

MusicBuddy counts a play once half the track has played or 4 minutes have
played, whichever comes first. Very short plays and skips do not count. Plex
webhooks require Plex Pass; without webhooks, Plex history is polled every 10
minutes and on startup. Plex webhook partial plays may rely on Plex's scrobble
event or history polling if the stop event omits a position. Music Assistant
plays arrive through its ListenBrainz scrobbler with a personal token (see
[Listening](#listening)). If plays are missing, check `Stats` > `Recent
listens` for the source badge, the `Listening` token status, and the Plex
webhook status.

### Unmatched plays

If a track cannot be matched to a known recording, the play is still recorded
and counted in stats, with an `Unmatched` badge on `Recent listens` (tooltip
"Not matched to a known recording yet"). MusicBuddy retries matching in the
background; if no match is found the play stays as played. Imports count too:
re-importing the same file skips duplicates.

### Artist identity conflict (409)

If adding or grabbing an artist returns 409, the same name exists on several
library rows. `Can't grab <name> yet` ("This artist matches two different
library entries. An admin needs to fix them before it can be added.") means
one row has the MusicBrainz ID and another has the TIDAL ID. The Add dialog's
`Couldn't add <name>` alert means several library artists without a TIDAL ID
share the name; have an admin select the intended local row in `Library` >
`Artists` and explicitly use `Match on TIDAL`. Explicit matching returns 409
rather than replacing or merging if either artist is already linked elsewhere;
linking an unlinked row leaves other duplicate rows in place. There is no
merge screen yet; an admin needs to fix the duplicate library artist rows.

### Downloads are disabled after linking

If the shared account is linked but downloads still do not start, check `Jobs`
> `Guards`: quiet hours may be active, free disk may be below the pause
threshold, or the daily track/data cap may be reached. Check `Jobs` for paused
or failed jobs and `Downloads` > `Failed` for the reason.
