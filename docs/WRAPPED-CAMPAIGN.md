# Aoede Wrapped — The shape of your sound

The 2026 campaign gives the annual story its own palette, typography and visual rhythm. It uses the existing Wrapped API and the existing owner and year checks. The browser and Android build render local campaign graphics, audio and share posters. Listening counts, rankings, eligibility and Top Songs playlist creation still come from the server.

## References and design decisions

The 2026 Wrapped media kit supplied reference frames for the intro, Top Song Journey, Top Artist and Artist Message, and the static share composition. The intro uses multiple layers of moving contours and holds the type until the motion settles. Song Journey puts the artwork and type on separate planes. The share image keeps the text grid steady while the portrait and colored bands carry the identity. The 2025 archive provided a comparison for framing and transitions. [Spotify Media Kit](https://newsroom.spotify.com/media-kit/) · [2026 kit](https://newsroom.spotify.com/media-kit/2026-wrapped-media-kit/) · [2025 kit](https://newsroom.spotify.com/media-kit/2025-wrapped-media-kit/)

Spotify Engineering's 2023 write-up illustrates a general animation layer for brand sequences and a native data layer for interaction and variable imagery. Aoede uses the same division with a local JSON campaign, Canvas paths and interpolations, and Web CSS for masks and lettering. These primitives cover the current scenes on Android API 21 and the web with no added renderer dependency. The two Lottie runtimes remain an option for a future campaign with authored After Effects sequences. [Spotify Engineering](https://engineering.atspotify.com/2024/01/exploring-the-animation-landscape-of-2023-wrapped) · [Lottie Android](https://github.com/airbnb/lottie-android) · [Lottie Web](https://github.com/airbnb/lottie-web)

The artwork uses an Aoede mark, solid aubergine and saturated accent inks. The shapes change from warped contour lines to offset sleeves, podium marks and an interleaved ribbon. Tangible artwork and dense numeric layouts sit on different visual planes. The title entrance uses a short cubic ease-out with an overscan mask. Rankings use a stagger, the top song rotates under a moving crop, and the racing bars interpolate from each artist's previous position. The race uses actual monthly played seconds for bar length with one scale across the year. It shows missing months and ends with the top artist from the annual summary.

## File map

| Area | Files | Responsibility |
| --- | --- | --- |
| Campaign | `Aoede/assets/wrapped_story/campaigns.json` | Campaign schema, year selection, ten palettes, durations and preview envelope |
| Android graphics | `WrappedCampaign.kt`, `WrappedArtistRace.kt` | Canvas graphics, reduced motion and monthly ranking positions |
| Android story | `NativeWrappedStory.kt`, `NativeUi.kt` | Scene flow, scroll and touch, safe insets, account-scoped resume, audio and native lifecycle |
| Android poster | `WrappedPoster.kt`, `AndroidManifest.xml`, `res/xml/wrapped_paths.xml` | Off-main-thread PNG rendering and scoped FileProvider sharing |
| Web | `story.js`, `graphics.js`, `story.css`, `wrapped_story.html` | Existing story engine, Canvas graphics and export, accessible composition and motion |
| Sound | `audio/wrapped-background.mp3`, `audio/light-transition.mp3`, `scripts/synthesize_wrapped.py` | Original 112 BPM synthesizer loop and opening cue. Regeneration uses Linux libmp3lame |
| Preview and checks | `scripts/preview_wrapped.py`, `scripts/capture_wrapped.py`, `scripts/test_wrapped.mjs`, `NativeAppearanceCaptureTest.kt`, `scripts/check.sh` | Loopback data and preview tones, browser recording, native screenshots and regressions |

To add a campaign, register a new key and year in the JSON file. Both clients use the default configuration for years without a custom campaign. All existing API paths can serve the campaign. The background layer receives the scene position, and screenshots and posters use the same local artwork primitives. PNG export uses a 1080 px Canvas with two independent layouts, including the five artists and songs when the data includes them. Web uses its file share capability or a PNG download.

The stage tracks elapsed time through focus and visibility changes. Background audio fades under previews and rises again between the countdown entries. The browser measures preview loudness with Web Audio where available. Android uses the existing gain endpoint and bounds preview volume. Regular playback is suspended by the Android presentation lifecycle. Returning to the story uses the current account and year to recover progress.

## Local review

Run `python scripts/preview_wrapped.py` from the repository with the development environment activated. Open `http://127.0.0.1:8765/wrapped/story/2026` for the web story. To see the same data in Android, install a development APK and use the loopback fixture as its test server. An emulator can use `adb reverse tcp:8765 tcp:8765` and the same HTTP loopback address. Sign in as `visual` with `fixture-only` and open Wrapped from Home. This server is a standalone development command bound to loopback and has no production route.

The visual review includes all ten scenes in Android, mobile web and desktop web. It also includes the two PNG sizes on each platform and a video-only recording of browser navigation. The data, images and preview tones come from the loopback fixture.

Generate the web captures with `python scripts/capture_wrapped.py /path/to/output` while the fixture is running. It exercises three viewport sizes, checks text width, pauses a live preview and verifies edge navigation, resume and both PNG sizes. Run `AOEDE_WRAPPED_PREVIEWS=/path/to/output ./gradlew :app:testDebugUnitTest --tests '*NativeAppearanceCaptureTest'` from `android` for the ten native captures. This mode checks the View tree, reduced-motion totals, the dedicated share URI and launcher intent, and both export dimensions.

The browser countdown advanced from the fifth song to the fourth while the previous preview stopped. A sample of 120 animation frames in headless Chromium at 390 × 844 during that scene had a median and 95th percentile of 16.7 ms. The repository suite completed with 420 Python tests passing and two skipped, plus the Wrapped and other browser checks.

The Android debug APK assembled successfully and all 201 Android tests passed with the capture fixture enabled. Robolectric verified the PNG sizes, the non-exported provider, and the share chooser intent. The Android emulator lost KVM access during the run, so final Android captures came from Robolectric.

The target is 60 frames per second on supported devices. The Canvas renderers reuse paths, drawing state and coordinates, and the clock stops repainting when paused. Image loading is bounded by the artwork cache; the loopback review characterizes behavior on the tested environments. Real-device GPU performance, screen readers and audio interruption behavior across hardware remain separate validation points.
