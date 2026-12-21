# Aoede user guide

Sign in at your server address to open the web player. For device setup, see [Android](ANDROID.md), [iPhone and iPad](IOS.md), [desktop](DESKTOP.md) or [Subsonic](SUBSONIC.md).

[Discover](#discover) · [Library](#browse-the-library) · [Collaborate](#collaborative-playlists) · [Player](#player-controls) · [Connect](#aoede-connect) · [Offline](#offline-listening) · [Settings](#account-and-provider-settings)

## Find your way around

The top search field searches music. The Home filters provide focused views:

- **All** — recent playlists, personal mixes, recommendations and other shortcuts;
- **Party** — available Party Rooms and the room creation flow;
- **Public** — playlists shared by other users on this server;
- **Community** — listener profiles and public collections, including connected servers when available.
- **Discover** — remote recommendations that are not already in the local library;
- **Radios** — live radio discovery and saved stations.

The side rail gives quick access to favorites and playlists. The player remains available at the bottom while you browse.

## About and app downloads

Open **About & updates** from the user menu or **More** on mobile. Compare your server version with the latest release, review the changes and download a client. Only an administrator can apply server updates. [All downloads](https://github.com/sPROFFEs/Aoede/releases/latest)

## Home and personal mixes

Home adapts to the library and listening activity available to your account. Its local-library mixes include:

- **Repeat** — tracks you return to most often;
- **Deep Cuts** — familiar music outside your most obvious repeats;
- **Favorites** — liked tracks and related music already in the library;
- **Rediscovery** — liked tracks that have not been played much recently.

Open a mix to play it or save its current contents as a normal playlist. Results evolve as listening history, favorites and the shared library change.

## Discover

![Discover recommendations and preview tracks in Glass](images/screenshots/desktop-glass-discovery.webp)

The **Discover** tab shows remote recommendations that are not already owned by the server. From a recommendation you can:

- preview it when a preview is available;
- download it into the shared pool;
- dismiss it from your feed.

Use **All**, **For You**, **Trending** and **Deep Cuts** to request a focused feed. Trending can retrieve the public YouTube recommendations when the personalized feed has none. Results depend on provider availability; an empty category is shown explicitly.

Dismissed recommendations are remembered by that browser. Downloaded music becomes available after the download and import job completes.

## Search and download music

Search can combine results from:

- the local Aoede/Navidrome library;
- Spotify;
- YouTube;
- Last.fm;
- MusicBrainz;
- connected Aoede federation peers, when enabled by an administrator.

Use the source filters to narrow the results. Local tracks can be played immediately. Remote tracks can be previewed or downloaded when the source supports it.

You can also open the global **Downloads** panel and paste a supported Spotify, YouTube, SoundCloud, Audius or Jamendo URL. Jobs show their current state, resolved source and downloader details. Failed jobs can be retried from the same panel.

Open a failed job to see the error and any fallback attempts.

Aoede reuses matching content already in the shared pool when possible, so two users do not need separate copies of the same track.

To import a complete collection, enable **Albums / Playlists** in Search or paste a collection URL into Downloads. Preview it, choose its name and type, and import its ordered songs into a private collection under your account. The collection's Downloads button shows progress and failed songs that can be retried. See [Importing Music](IMPORTING-MUSIC.md) for provider requirements and limits.

## Browse the library

**Your Library** separates playlists, songs, artists, albums and genres. **Songs** searches the shared pool by title, artist or album and sorts by title, artist or recently added. **Previous / Next** pages cover the full library, including more than 500 entries. Artist, album-tag and genre groups use the same song rows with queue, favorites, playlist and party actions. Favorites remain available from the heart shortcut in the side rail.

Choose **Create → Album** to create a curated album manually. **Albums** shows saved albums by default: created, imported, shared or synchronized collections. Downloading a single song does not add an album to this list. Search, sort or paginate these albums, and open one to remove songs or change their order once its import finishes. Curated albums use the same editing, collaboration, sharing, and offline controls as playlists.

Enable **Browse albums from song metadata** to browse the pool's song-tag groups separately. These groups may be incomplete and are not editable collections; turn the option off to return to saved albums. Existing song tags and pool files are preserved.

Offline library metadata is saved separately for each account. After upgrading from an older version, connect once to refresh that account's saved metadata; previously downloaded audio remains on the device.

## Normal playlists

Create a playlist from the Library view or save one from a mix. Playlist owners can:

- rename or delete the playlist;
- add, remove and drag tracks into a new order;
- upload a cover or choose a cover already present in the playlist;
- switch the playlist between private and public.

The **Public** Home tab lists playlists and curated albums shared by users on this server and connected federation nodes. You can save a read-only local copy of another user's collection and sync that copy when its source changes. Synced copies cannot be edited or published as if they were the original; create a separate playlist if you want an independent version.

## Collaborative playlists

![Choose collaborators for a playlist](images/screenshots/desktop-vitrine-collaborators.webp)

Choose **Create → Collaborative playlist** on mobile, or use **New Playlist** in the Library to open the same creation menu. After naming the playlist, select a user in the invitation picker. Remote listeners appear as **username @ node**; select that entry to invite the correct account. A typed username without a selected remote entry refers to a local user. You can also open **Collaborators** on any ordinary playlist or curated album you own to invite users later.

Invited users see the shared playlist in their Library and in the Add to Playlist picker. They can add, remove, and reorder songs. On a phone, tap a song's reorder handle and choose **Move up** or **Move down**; desktop drag-and-drop is also supported. Changes appear for other users through the normal refresh cycle (up to 30 seconds while the app is visible). A stale reorder is rejected and the latest playlist is reloaded.

The owner alone can rename, publish, change the cover, delete the playlist, or manage collaborators. Collaborators can leave using **Leave playlist**. Removing a collaborator immediately revokes editing access; public playlists remain viewable. Public visibility does not grant editing rights. Invitations require a connection, and smart playlists and synced copies cannot accept collaborators. Collaborative edits update the owner's Navidrome export; collaboration itself is managed in the Aoede webapp.

## Federated community and collections

Community and user search include listeners from connected nodes. Open a remote profile to see its public playlists, curated albums, favorite songs and listening statistics. Node labels distinguish accounts with the same username; a remote profile never becomes your local account.

Public collections can be played in order, shuffled, queued and copied into your Library. A synchronized copy keeps the original type and ordered entries, including repeated songs. **Sync from Source** refreshes its contents; it does not download the remote audio. The source must remain reachable and accessible. Making a source private or removing an invitation stops further access through that collection.

For collaboration, both servers must run **1.2.8 or newer** and their administrators must connect federation in both directions with matching public peer URLs. An invited listener sees the collection in Library and the Add to Playlist picker, can add songs from either connected pool, remove a specific entry, reorder songs or leave. The owning server checks every edit. Public sharing and invitations remain separate: a private collection is visible to its collaborators but does not enter the public feed.

Songs retain their source node when added to another collection or a federated party. A party host must also subscribe to each song's source node; missing catalogue entries are fetched when needed. Collections containing remote songs require a federated party when used as its initial queue.

Federated audio and edits require a connection; offline audio downloads and Navidrome/Subsonic M3U exports currently contain local pool files only. Older or unavailable nodes are omitted from discovery without hiding local content. See [Administration](ADMINISTRATION.md#federation-beta) for setup.

## Smart playlists

Smart playlists are rule-based views of the current library rather than fixed track lists. When creating or editing one, you can combine:

- artist, album and genre filters;
- minimum and maximum release year;
- tracks added within a number of days;
- a minimum play count;
- tracks not played for a number of days;
- favorites only;
- result limit and sort order.

Use **Preview** before saving to check the match count and rule summary. Use **Refresh** on an existing smart playlist to recalculate it immediately. Relevant library and favorite changes can also refresh its contents automatically.

## Player controls

The compact player and full-screen player provide:

- play/pause, previous and next;
- seek, mute and volume;
- shuffle and repeat;
- favorite and add-to-playlist actions;
- lyrics, queue and sleep timer controls.

Repeat cycles through off, queue repeat and repeat-current-track. The sleep timer cycles through off, 15, 30 and 60 minutes and pauses playback when it expires.

With shuffle and queue repeat off and no manually queued song, **Next** on the last track leaves playback and the player unchanged. This also applies to headphone, widget and system media controls. When the track actually finishes, Aoede releases its audio source and closes the player, including an open fullscreen view.

On a phone, swipe across the compact player or the fullscreen artwork to change tracks. Swipe down on the artwork to minimize. On desktop, press Escape to return to browsing. Use **Follow current line** to resume scrolling after browsing lyrics.

### Queue and playback state

Open the queue to drag tracks into a new order or remove them. Manually queued tracks play before the remaining album, playlist or other playback context.

Aoede can restore the queue, position, shuffle, repeat and volume. If two devices save changes independently, the latest saved state wins. Party Rooms have their own queue.

## Aoede Connect

Use Connect to move from headphones to a computer or control a player across the room. Use server **1.4.1+** and the current web interface or native Android **1.2.19+**.

1. Sign in with the same account on both devices. In **Settings → Playback**, enable **Aoede Connect** on each one. The switch is off by default.
2. Play a local library track on the first device. Keep both clients open and Android in the foreground. Leave any Party Room first.
3. On the second device, select **Playback devices**. Allow a few seconds for the other player to appear. Use **Play**, **Pause**, **Previous** or **Next** to control it.
4. Choose **Play here** to start the current song near its reported position. Once playback starts, Aoede asks the source device to pause.

Only the current local track transfers. The full queue, live radio and federated streams do not transfer. Disable Connect on devices that should stop accepting commands.

![Connect and offline refresh controls under Playback](images/screenshots/desktop-cyberpunk-connect.webp)

## Offline listening

Save local tracks, albums or playlists to the device while online. Open **Device downloads** to play saved music. Removing a local download leaves the server copy intact. Clearing site data or uninstalling the app can remove downloads.

Enable **Refresh offline playlists automatically** in **Playback** on each device that should check saved playlists for new local songs. Aoede checks about every 30 minutes while open and keeps existing files. Sync pending edits first. Android waits for an unmetered connection. The browser skips known cellular and data-saving connections but may use mobile data if it cannot identify the network.

| Mobile web | Native Android |
|---|---|
| ![Offline playlists in mobile web](images/screenshots/mobile-vitrine-offline.webp) | ![Android device downloads](images/screenshots/android-classic-offline.webp) |

## More player options

### Lyrics

Open the lyrics panel from the player. When synchronized lyrics are available, the current line follows playback; plain lyrics are shown otherwise. Lyrics are retrieved through the Aoede backend and cached for later use.

### Per-device playback preferences

In **Settings → Playback**, you can enable volume normalization and choose a fade duration between tracks. These preferences are stored in the current browser and do not automatically follow your account to another device.

## Favorites and smart radio

Use the heart action to maintain your favorites. Favorites influence personal mixes and can be used as a smart-playlist rule.

Artist and track menus can start a smart radio using related music already available in the local library. Results improve as the library grows.

## Live radio

Open **Home → Radios** to browse editorial stations or search by station or city. You can play a live station immediately, save it to your Navidrome library, and remove saved stations later.

## Wrapped

Open **Watch Wrapped** on Home during the period set by your administrator. [Watch the annual story, save Top Songs or share a poster](WRAPPED-CAMPAIGN.md).

## Party Rooms

Party Rooms let multiple Aoede users listen to one synchronized queue. The room host controls playback, while guests follow the shared room state. A room may optionally allow guests to add songs.

Read [Party Rooms](PARTY-ROOMS.md) for creation limits, permissions and synchronization behavior.

## Request a track deletion

Use the flag/delete-request action on a local track when it should be removed from the shared library. Enter a reason for the administrator; duplicate pending requests for the same track are prevented.

The top-bar response indicator shows approvals, rejections and any administrator response. A request does not remove a file until an administrator approves it.

## Account and provider settings

Settings are grouped into **Account**, **Appearance**, **Playback**, **Integrations** and **YouTube authentication** tabs. Switching tabs preserves unsaved fields on the page; saving a form restores the selected tab. On a phone, swipe the tab strip horizontally to reach additional categories.

Choose [Classic, Glass, Vitrine, Vice or Cyberpunk](THEMES.md) in **Appearance**. Your choice follows your account. Connect and offline refresh are separate settings on each device.

Settings let you:

- upload an avatar;
- change your password;
- configure optional Spotify and Last.fm metadata credentials;
- set metadata-provider priority;
- upload YouTube cookies for content that requires an authenticated browser session;
- configure per-device playback preferences;
- sign out.

Treat provider secrets and YouTube cookies as credentials. Do not share them or commit them to the repository.

If **Remember me** is selected at login, Aoede stores a signed, HTTP-only session cookie rather than saving the password in the browser. The session duration is controlled by the server administrator.

## Mobile listening

Open your server in your mobile browser. Choose **Add to Home Screen** or **Install app** if available. Browser storage and background playback depend on the device.

[Native Android](ANDROID.md) · [iPhone and iPad](IOS.md) · [Desktop](DESKTOP.md) · [Subsonic](SUBSONIC.md) · [Troubleshooting](TROUBLESHOOTING.md)
