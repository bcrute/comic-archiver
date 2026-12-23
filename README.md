# Comic Archiver

> **Tapas closes on 31 March 2027.** Tapas says what you've unlocked there cannot be moved to another app, and
> purchases are not refunded. If you've paid for comics or novels on Tapas, this app saves them to your own
> computer before they're gone.

Comic Archiver saves the comics and novels you can read on Tapas to your own computer, so you have
your own copy of what you've bought and unlocked.

You sign in to the site inside the app, press **Start**, and it works through your library. You can stop it whenever
you like; next time it picks up where it left off.

Comics are saved as CBZ files and novels as EPUB files, which open in most comic and e-book reader apps. Everything
goes into a folder called `Comic Archiver` in your user folder on desktop, one folder per series.
On Android, downloads are available in Library immediately. Choose **Comics folder** in Settings
to keep verified copies of existing and future downloads in a folder you can open in Files.
You can skip this choice or turn off future copies and keep the files you already have.

## Your privacy

**Comic Archiver doesn't track you, and your login only ever goes to the comic site.**

- **No tracking of any kind.** No analytics, no usage statistics, no crash reports, no ads. The app sends me
  nothing. The one thing it can fetch from my website is a small version file, and only when you press
  **Check for updates** or turn on the daily check, which is off by default (see [Version checks](#version-checks)).
- **Your password goes straight to the comic site.** When you sign in, you're typing into the comic site's
  own sign-in page, shown inside the app's window. Your password goes to the site, just as it would in your web
  browser. The app never reads it and never saves it.
- **What the app keeps, and where.** Once you're signed in, the site hands back a sign-in cookie, the same thing
  that keeps you logged in in a web browser. The app keeps it in your private app data so it can download your episodes,
  and only ever sends it back to that same site. Signing out in **Settings → Downloads** removes it from your
  computer, and uninstalling removes every one. That signs out only the app: your account on the site, and
  anywhere else you're signed in, aren't affected.
- **Changing libraries.** You can keep using the same site account when you change folders.
  On desktop, opening a library from an older version moves its saved login into private app storage.
  Older libraries with different saved logins keep their own accounts. Copies made before upgrading can still contain the old login files.
- **Who the app talks to.** The comic site you picked, and the servers it keeps its images on. That's it, unless
  you turn on more. If you choose to back up to your own Backblaze B2 cloud storage, the app also talks to
  Backblaze, using the key you give it, and downloads a small helper program (rclone) from its official page once,
  checking that it's the genuine file. Update checks are off by default; if you choose **Check for updates** or
  turn on automatic checks, the app reads a small version file from this project's website, sending no sign-in,
  library or account information.

The sign-in page is the comic site's real page, so it behaves the way that site normally does in your browser.

You don't have to take my word for any of this: all of the app's code is here for anyone to read.

## Getting it

Download the newest version from the [Releases page](https://github.com/bcrute/comic-archiver/releases/latest).
There's a version for Windows 10 and 11, one for Linux and a first one for Macs with an Intel processor. The
Releases page explains how to install it, including the warnings Windows and macOS show because the app isn't
signed by a recognized publisher yet.

The Mac version is new: it is tested on macOS 15 on an Intel processor, and Apple has not notarized it. Build
notes are in [the macOS development instructions](docs/development.md#build-the-macos-package).

## Using it

1. On the Tapas card, click **Sign in** and enter your Tapas email and password.
2. Press **Start** to save the episodes you selected.

If you normally sign in with Google or Facebook, those buttons may not work inside the app. Set a password on your
account first (sign in the usual way in your web browser and look in the site's account
settings), then sign in to the app with your email and that password. Copying and pasting from a password manager
works; browser extensions don't run inside the app.

Downloads and storage cards show Free, Bought / unlocked, Limited and Unknown type
episodes, with separate saved and pending counts. These are recorded classifications;
unknown types remain unclassified. The provider's reader establishes access; catalogue flags alone do not reject a complete reader response.

Use **Download: All types** on a provider's dashboard card to choose Paid / unlocked,
Free, Limited unlocks, and Unknown type episodes. All types are initially selected.
Paid / unlocked also includes free episodes from series with a recorded permanent
purchase or unlock. Uncheck Free to leave unrelated free-only series out of future
downloads, including restoration of deleted episodes. With Free unchecked the app also
skips the site's Free Episodes list, and a series known only from that list is not
checked or listed, which makes listing much shorter; with Limited unlocks unchecked as
well, the Wait Until Free list is skipped the same way. A series you bought from, saved
an episode of or picked yourself always stays. Choices are saved separately
for each provider and never delete existing files. Press **Pause** before changing
episode types or extras during a scan or download. After saving, press **Start**
or **Continue** when you're ready. Limited unlocks are
existing grants only: the app never starts WUF timers, claims episodes, or buys
anything. Unknown type keeps episodes whose provider labels are inconclusive
eligible for the reader to check; deselecting it excludes those unknown types.
Unknown type can include free episodes when the provider cannot identify their
type, so deselect that category as well for confirmed paid series only.

With **Free** selected, a fresh Tapas Start discovers series from the comic and novel sitemaps
and the public directories, including Community and Mature. The app starts with the user’s lists and
purchase history, reuses exact series links when it finds them in the sitemap, and resumes interrupted checks.
A series can be marked paid and still offer free episodes. The app checks the episode listings
for access before downloading.

On Tapas, when **Paid / unlocked** is the only type checked, **Thorough ownership check**
is on by default. Tapas purchase history can miss permanent unlocks, so the app also
checks Subscribed, Updated and Recent. This can take hours. Turn it off for a
purchase-history-only check. The app remembers your choice. Both modes keep
the same paid-only file choices, including free companions in a series with a permanent unlock.

If Tapas loses your place, **Restoring purchase history** shows how many pages
the app has revisited to reach the saved position. It keeps the series it found.
If purchases repeat across pages or disappear during recovery, open **Details**
after the scan and choose **Retry purchase history** to check again.

### Optional episode extras

On a provider's dashboard card, open **Download: All types** (or its current
selection), scroll to **Also save**, choose the extras you want, and press
**Save**. Every extra starts off; choices are saved separately for each provider.

| Provider | Creator's notes | Background music | Episode counts | Readers' comments |
|---|---|---|---|---|
| Tapas | Yes | Yes | Views, likes and comment count | Newest first, up to 300 per episode |

Only extras the provider supplies for an episode your account can still access
can be saved. A comment count is separate from the comments themselves. Counts
are a snapshot taken when collected, not a live counter.

**Already saved your comics?** Starting with version 0.5.4, select
the extras later, then press **Start** or **Continue**. The app revisits recorded,
already-saved episodes for missing selected extras before downloading new
episodes. Existing CBZ/EPUB files and previously saved extras are kept; comic
pages are not downloaded again. Completed extras are remembered across restarts,
so starting again does not keep fetching them.
In 0.5.3, extras are collected only when an episode is first saved.

Extras are stored separately from CBZ/EPUB files, under
`.archive-state/extras/<provider>/<series>/<episode>.json` in the working library,
with music saved as sound files alongside the JSON. They are not yet included in
cloud copies or exported episodes, or displayed inside the app. On Android,
they remain in the app's private working library; saving a copy of a comic or
novel does not include its extras.

### Your saved library

In desktop **Library** or Android **Library → Library options → Choose downloads**,
type part of a title in **Find series**. On desktop, Ctrl+F (Command+F on macOS)
selects the search field and Escape clears the text. On Android, tap **Filters**
to choose a starting letter or title order. The count includes recorded titles
on pages you haven't opened, even when you have no saved episodes yet. A partial
scan can only show what the app has found so far. Search works offline.

For example, typing `moon` finds *Paper Moon* and *Moon River*. Choose **Starts
with M** to keep *Moon River*. The × clears only the text. **Clear filters**
returns to the unfiltered list and keeps the sort order and your episode choices.
**Check all** and **Uncheck all** apply to the whole library, so clear text and
letter filters before using them.

On Android, **Library → Series** searches saved titles. Combine **Find saved
series** with **Comics** or **Novels**, a starting letter and **Most saved**.
Expand a result and tap **Open** to use an external app. Use **Files** and its
**Search** button for individual saved files.

The Library page expands from provider to series to recorded episodes, with a
saved/pending indicator for each episode. Format shows CBZ/EPUB (or the recorded
legacy format); Access shows free/unlocked/limited classifications and marks
mixed series. Unknown values stay explicit. The list reads the local inventory.
Saved can include cloud storage, and an unlisted episode may simply not have
been discovered yet. **Refresh** updates the indicators and keeps open rows in view.

On desktop, go to a signed-in provider on the Dashboard. Open **Download**,
select **Episode list only**, then press **Start** to fetch titles and availability.
Pause active file downloads for that provider before switching modes. When the
list is ready, open **Library** and expand a
series to check or uncheck individual episodes. Checking or unchecking the whole
series replaces its individual choices. The table header checkbox applies to
every provider in this working library, including future discoveries. A dash
shows a mix of checked and unchecked entries.

On Android, select **Episode list only** from the provider’s Download menu in **Downloads** and tap **Start**.
Tap **Choose series** on the site card to select series and individual episodes.
You can also use **Library → Library options → Choose downloads**. Switch back to **Episode files**
before starting a file download. Choices are kept
per provider and working library. Everything starts checked in a new library
or when updating an installation without saved choices.

On Android, **View saved files** opens the active library. **Switch library** shows the other
libraries on this phone. **Add library from folder** makes a local copy. The app reuses your site sign-in when the account matches.
Your login stays in the app’s private storage.
To open files from another folder without switching libraries, choose **Browse another folder**
in Library options.

Unchecking keeps saved CBZ/EPUB files and extras. Episode-type and extras
settings still apply to what you choose.
Changing individual series or episodes in **Library** briefly pauses a running
download, then resumes it. A paused download stays paused.
When you're ready to download, go to **Dashboard** and choose
**Start** or **Continue** for the provider.

If you'd like a copy in the cloud as well, the app can also save to your own Backblaze B2 storage. Settings walks
you through setting it up.

To update, install the new version over the old one; don't uninstall first. On Windows, run the new setup file. On
Linux, close Comic Archiver, then unpack the new version and start it; it offers to delete the older copy. Either
way you stay signed in, and your settings and saved episodes stay.

Uninstalling signs the app out of every site and removes your Backblaze key from this computer. Your saved episodes
stay. On Windows, uninstall it from **Settings → Apps** as usual. On Linux, right-click Comic Archiver in your
applications menu, choose **Uninstall**, then delete the folder you unpacked it into.

## What works

| | |
|---|---|
| Tapas | Works |
| Windows 10 and 11 | Works |
| Linux | Works |
| macOS (Intel) | First version; tested on macOS 15, not notarized |
| macOS (Apple silicon) | Not available yet |

## Other ways to save your comics

Since Tapas announced its closing, community guides often point to Mihon, HaruNeko and Suwayomi. Those are good
tools, and if you already read in one of them, keep using it. Comic Archiver is different:

- It saves **novels as well as comics**. Novels come out as EPUB files that open in any e-book reader. If you've
  bought novels on Tapas, check that the tool you choose saves them; not all do.
- It's one program you install and press Start. No extension repositories to add, no phone, no Docker.
- It saves what your account has bought or unlocked on Tapas, and picks up where it left
  off.

Tapas discovery includes the account Library’s Wait Until Free list as well as Free Episodes
(Free Episodes only while the Free episode type is chosen; Wait Until Free while Free or
Limited unlocks is).
With Free enabled, a fresh Tapas round also checks the public comic and novel sitemaps and the
main, Community and Mature directories. A paused round keeps its original scope when resumed.
Public discovery saves its place between batches. Comic and novel editions are matched by Tapas ID.
A series marked Paid can have free episodes. The app checks the episode summaries supplied for
each series and opens the reader for a selected download. A partial source appears on the site card.
These lists supply series to check; appearing there does not establish episode access or
activate an unlock. The app still uses readable episode candidates and the authenticated
reader response. It does not claim tickets, spend currency, or activate waiting periods.
If a listed series’ header returns 404 or 410, its observed numeric identity and title allow
the app to check the episode list and reader. Authentication failures, throttling, invalid
identities, incomplete content, and other metadata errors retain their existing checks.

## Building it yourself

Notes for building the app, checking a change and making a release are in
[docs/development.md](docs/development.md).

## How it's tested

More than 2,000 automated tests check the app. Before every release, a separate check deliberately breaks the code
in more than 500 places and makes sure the tests notice each one. The app is then built, installed, started and
uninstalled on Windows 11, and built and started on Linux. A release goes out only when all of that passes.

Comic Archiver is written with the help of AI coding tools, and every change goes through those same checks.

## License

MIT; see [LICENSE](LICENSE). Bundled components are listed in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md).

### Version checks

In builds with the update checker, open **Settings → About → Check for updates**.
Automatic checks are **off by default**. You can opt into checking once a day and
turn that setting off again on the same page. A manual check does not turn it on.
Checks read a small version file from the official website, sending no account,
sign-in or library information. The website host sees the usual connection
information, including your IP address. Updates open the official download page;
the app does not download or install a replacement automatically.
