# Listen to Aoede on iPhone and iPad

## Install the web app

Open your Aoede server in Safari, sign in and choose **Share → Add to Home Screen**. This option needs no IPA or developer signing. The mobile layout and themes come from your server. Offline storage and background playback depend on iOS.

| Mobile web library | Fullscreen playback | Discovery |
|---|---|---|
| ![Mobile library in Classic](images/screenshots/mobile-classic-library.webp) | ![Mobile player in Vitrine](images/screenshots/mobile-vitrine-player.webp) | ![Discover music in Cyberpunk](images/screenshots/mobile-cyberpunk-discovery.webp) |

## Use the iOS wrapper

The wrapper displays your server's web app using WebKit. It adds server setup, background audio and system playback controls. The images above show the responsive web interface.

1. Download the [IPA](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-ios.ipa) and its [SHA-256 checksum](https://github.com/sPROFFEs/Aoede/releases/latest/download/aoede-ios.ipa.sha256).
2. Sign and install the IPA with your preferred compatible sideloading tool. Signing and renewal requirements depend on your setup.
3. Enter the server root, such as `https://music.example.com`, select **Connect** and sign in.
4. Use the Lock Screen or Control Center for playback. The wrapper recognizes `aoede://settings` inside the app to reopen server setup.

[User guide](USER-GUIDE.md) · [Connect a Subsonic app](SUBSONIC.md) · [Troubleshooting](TROUBLESHOOTING.md)
