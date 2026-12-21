# Aoede for Android

The [native Android APK](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-android.apk) includes its own interface, audio player and device library. It connects to your Aoede server. WebView is only needed for compatibility mode or migration from the older web client.

| Your library | Fullscreen player | Lyrics |
|---|---|---|
| ![Native Android library in Cyberpunk](images/screenshots/android-cyberpunk-library.png) | ![Native Android player in Vice](images/screenshots/android-vice-player.png) | ![Android synchronized lyrics](images/screenshots/android-classic-lyrics.webp) |

## Install and update

1. Use Android 5.0 or later and Aoede server 1.3.1 or later. Update the server first for new features.
2. Install the APK from [official releases](https://github.com/sPROFFEs/Aoede/releases/latest). Android may ask you to allow installation from the browser or file manager.
3. Enter the server root, for example `https://music.example.com`, then sign in. Use explicit HTTP only on a trusted private network.
4. Open **More → Appearance & settings** for [themes](THEMES.md), playback and device options.

**About & updates** offers compatible builds. Aoede checks version, file size, checksum, package and signing certificate before handing installation to Android. Confirm the system installer to finish.

If sign-in asks for an update on an up-to-date server, check that the running backend serves `/api/mobile/v2/context`. Without a session, expect HTTP 401. A 404 can indicate an outdated process or proxy route. Check the last server update before reinstalling.

## Player and Connect

Swipe across the compact player or fullscreen artwork to change tracks. Swipe down on fullscreen artwork to minimize. Tap the artist name to open the artist page. Headphone disconnection pauses playback.

With **Android 1.2.19+ and server 1.4.1+**, turn on **Playback → Aoede Connect** on both devices using the same account. Keep the native app in the foreground. Select **Playback devices** to control the other player or **Play here** to take over the current library song. The queue stays on the source device. Leave Party Rooms and Wrapped before connecting.

## Offline music

Save local tracks, albums or playlists before disconnecting. A remembered sign-in lets you open **Device downloads** during an outage. Downloads belong to the account and server that saved them. Removing a device download leaves the server copy intact.

**Playback → Refresh offline playlists automatically** checks for new songs about every 30 minutes while the app is open on an unmetered network. Existing downloads are kept. Review unsynced favorites and edits in **Storage & migration → Pending offline changes**.

## Dynamic Island and widgets

| Music island | Home-screen widget |
|:---:|:---:|
| ![Expanded Vice music island controls](images/screenshots/android-island-expanded.webp) | ![Android widget with track artwork and controls](images/screenshots/android-widget.webp) |

- Enable **Dynamic Island · this device** in appearance settings and allow **Display over other apps**. It is off by default. Adjust position, size, handle and touch area with the live preview.
- Minimize Aoede to see the island. Tap the handle if Android intercepts touches near the camera. Tap outside the expanded controls to collapse them. A paused track can stay visible while the app task remains open.
- Add an Aoede widget from your launcher's widget picker. The widget, notification and island control the same player.
- Some lock screens hide overlays. Use Android's media controls there. Force-stopping the app ends playback and removes the island.

## Moving from the installed web client

After upgrading, sign in with the original account and choose **Storage & migration → Import previous installed library**. Aoede copies verified downloads and supported pending edits. It keeps the old library for review.

Use **Installed web client · compatibility** to revisit the earlier interface, or change **Native Android interface** in server setup. Switching stops the active player and can require a new sign-in.

## Release files

| Download | Purpose |
|---|---|
| [aoede-android.apk](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-android.apk) | Current signed native app |
| [aoede-android-source.zip](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-android-source.zip) | Android project and bundled frontend source |
| [Installed web client 1.1.22](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-android-webview-1.1.22.apk) | Previous bundled web client · [Source](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-android-webview-1.1.22-source.zip) |
| [Remote wrapper 1.0.5](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-android-wrapper-1.0.5.apk) | Original remote wrapper · [Source](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-android-wrapper-1.0.5-source.zip) |

Backup builds share the package identity. Android may require uninstalling to downgrade, which removes local data. Try compatibility mode first.

## Provider verification

Administrators can open the verification browser in **Download Manager**. Wait for startup, tap the form controls and use **Check verification** when done. If the image stops updating, choose **Refresh page image**.
