package com.aoede.twa

import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.view.Gravity
import android.view.MotionEvent
import android.view.ViewConfiguration
import android.graphics.Typeface
import android.text.TextUtils
import kotlin.math.abs
import kotlin.math.ln
import kotlin.math.roundToInt
import android.view.View
import android.widget.*
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import androidx.media3.datasource.DataSource
import androidx.media3.datasource.DefaultDataSource
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import org.json.JSONObject

/** Native translation of wrapped_story/story.js and its mobile CSS; no browser/audio bridge. */
@androidx.annotation.OptIn(androidx.media3.common.util.UnstableApi::class)
class NativeWrappedStory(
    private val ui: NativeUi,
    private val data: JSONObject,
    private val saved: android.os.Bundle? = null,
) : FrameLayout(ui.activity) {
    private val numberFormat = java.text.NumberFormat.getIntegerInstance()
    private val fg = 0xfff7f2ee.toInt()
    private val muted = 0xadf7f2ee.toInt()
    private val border = 0x2ef7f2ee
    private val main = Handler(Looper.getMainLooper())
    private val songs = NativeWrapped.tracks(data).filter { NativeTrack.localId(it) > 0 }.take(100)
    private val artists =
        NativeTrack.items(data.optJSONArray("top_artists"))
            .filter { it.optInt("stream_count") > 0 }
            .take(5)
    private val scope = ui.api.scope
    private val progressStore = context.getSharedPreferences("wrapped_story", android.content.Context.MODE_PRIVATE)
    private val progressKey = "$scope:${data.optInt("year")}"
    private val remembered = saved ?: runCatching {
        JSONObject(progressStore.getString(progressKey, null) ?: return@runCatching null).let { value ->
            android.os.Bundle().apply {
                putInt("slide", value.optInt("slide"))
                putLong("elapsed", value.optLong("elapsed"))
                putBoolean("paused", value.optBoolean("paused"))
            }
        }
    }.getOrNull()
    private var index = remembered?.getInt("slide")?.coerceIn(0, 9) ?: 0
    private var elapsed = remembered?.getLong("elapsed")?.coerceIn(0, 50000) ?: 0L
    private var last = 0L
    private var userPaused = remembered?.getBoolean("paused") ?: false
    private var completed = false
    private var foreground = true
    private var focusSuppressed = false
    private var previewFailureShown = false
    private var closed = false
    private var previewSlot = -1
    private var previewGain = 1f
    private var previewGeneration = 0
    private val gains = mutableMapOf<Long, Float>()
    private var playCounter: TextView? = null
    private var displayedPlays = -1
    private var party = data.optJSONObject("_party")
    private var soundtrack: ExoPlayer? = null
    private var preview: ExoPlayer? = null
    private val campaign = WrappedCampaign.load(context, data.optInt("year"))
    private val scene = WrappedBackdrop(context, campaign)
    private val reduced = ui.reducedMotion()
    private val year = data.optInt("year")
    private val listener = ui.api.username.ifBlank { data.optJSONObject("user")?.optString("username").orEmpty() }
    private val minutes = data.optDouble("minutes_listened", 0.0).takeIf { it.isFinite() && it >= 0 } ?: 0.0
    private val playCount = data.optInt("qualified_event_count", data.optInt("event_count"))
    private var chapter: LinearLayout? = null
    private var chapterDirection = 0
    private var counter: TextView? = null
    private var lastCount = -1
    private var mask: View? = null
    private val maskBounds = android.graphics.Rect()
    private var maskComplete = false
    private var race: WrappedArtistRace? = null
    private val repeatRows = mutableListOf<View>()
    private var highlighted = -1
    private var holding = false
    private var pressX = 0f
    private var pressY = 0f
    private var trackingTouch = false
    private var pressHeld = false
    private val hold = Runnable {
        if (trackingTouch) {
            pressHeld = true
            holding = true
            applyPause()
        }
    }
    private val column = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
    private val progress = LinearLayout(context).apply { gravity = Gravity.CENTER_VERTICAL }
    private val stage =
        ScrollView(context).apply {
            isVerticalScrollBarEnabled = false
            isFillViewport = true
            clipToPadding = false
            setPadding(dp(14), dp(10), dp(14), dp(12))
        }
    private val previous: NativeIconButton
    private val toggle: NativeIconButton
    private val next: NativeIconButton
    private val transport: (String, Long) -> Unit = { action, _ ->
        when (action) {
            "pause" -> pause(true)
            "play" -> pause(false)
            "nexttrack" -> go(1)
            "previoustrack" -> go(-1)
            "stop" -> {
                pause(true)
                releaseAudio()
                ui.hidePlayer()
            }
            "openplayer" -> Unit
        }
    }

    private val clock =
        object : Runnable {
            override fun run() {
                if (closed || !isAttachedToWindow) return
                if (scope != ui.api.scope) {
                    ui.hidePlayer()
                    return
                }
                val now = SystemClock.uptimeMillis()
                if (!paused && last > 0) elapsed += (now - last).coerceIn(0, 100)
                last = now
                updateProgress()
                if (!paused) {
                    sample()
                    animateScene()
                    if (elapsed >= interval()) {
                        if (index < 9) go(1)
                        else pause(true)
                    }
                    if (reduced) main.postDelayed(this, 80) else postOnAnimation(this)
                } else main.postDelayed(this, 100)
            }
        }

    private val paused
        get() = userPaused || holding || !foreground || focusSuppressed

    private fun dp(value: Int) = ui.dp(value)

    fun applySafeInsets(left: Int, top: Int, right: Int, bottom: Int) {
        column.setPadding(left, top, right, bottom)
    }

    private fun text(value: String, size: Float, weight: Int = 400, color: Int = fg) =
        TextView(context).apply {
            text = value
            textSize = size
            typeface = Typeface.create(if (weight >= 700) "sans-serif-black" else "sans-serif", Typeface.NORMAL)
            includeFontPadding = false
            setTextColor(color)
            ui.design.lines(this, 1.5f)
        }

    init {
        tag = "native-wrapped-story"
        setBackgroundColor(0xff211332.toInt())
        scene.density = (ln(1.0 + minutes) / ln(525601.0)).toFloat().coerceIn(0f, 1f)
        addView(scene, LayoutParams(-1, -1))
        addView(column, LayoutParams(-1, -1))
        val header =
            LinearLayout(context).apply {
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(14), dp(14), dp(14), dp(8))
            }
        column.addView(header)
        fun link(label: String, action: () -> Unit) =
            Button(context).apply {
                text = label
                isAllCaps = false
                ui.design.typography(this, 13.12f)
                setTextColor(fg)
                setPadding(dp(9), dp(8), dp(9), dp(8))
                minWidth = 0
                minimumWidth = 0
                minHeight = dp(44)
                background = ui.design.shape(0x57000000, 10).apply { setStroke(dp(1), border) }
                setOnClickListener { action() }
            }
        header.addView(link("Summary") { summary() }, LinearLayout.LayoutParams(-2, dp(44)))
        header.addView(
            progress,
            LinearLayout.LayoutParams(0, dp(44), 1f).apply { setMargins(dp(8), 0, dp(8), 0) },
        )
        header.addView(link("Close") { ui.hidePlayer() }, LinearLayout.LayoutParams(-2, dp(44)))
        column.addView(stage, LinearLayout.LayoutParams(-1, 0, 1f))
        val controls =
            LinearLayout(context).apply {
                gravity = Gravity.CENTER
                setPadding(dp(14), dp(10), dp(14), dp(18))
            }
        column.addView(controls)
        fun control(glyph: String, label: String, action: () -> Unit) =
            NativeIconButton(context, fg, "glass").apply {
                text = glyph
                contentDescription = label
                setPadding(dp(12), dp(12), dp(12), dp(12))
                background = ui.design.shape(0x57000000, 999).apply { setStroke(dp(1), border) }
                setOnClickListener { action() }
                controls.addView(
                    this,
                    LinearLayout.LayoutParams(dp(46), dp(46)).apply {
                        setMargins(dp(5), 0, dp(5), 0)
                    },
                )
            }
        previous = control("chevron-left", "Previous slide") { go(-1) }
        toggle = control("pause", "Pause story") { pause(!userPaused) }
        next = control("chevron-right", "Next slide") { go(1) }
        render(0)
    }

    override fun onAttachedToWindow() {
        super.onAttachedToWindow()
        if (!ui.player.present(transport)) {
            post { ui.hidePlayer() }
            return
        }
        ui.app.mediaController.receive(
            JSONObject()
                .put("type", "metadata")
                .put("title", "Aoede Wrapped ${data.optInt("year")}")
                .put("artist", ui.api.username)
                .put("album", "Wrapped")
                .toString()
        )
        for (action in listOf("nexttrack", "previoustrack", "seekto")) ui.app.mediaController
            .receive(
                JSONObject()
                    .put("type", "action")
                    .put("action", action)
                    .put("enabled", false)
                    .toString()
            )
        run {
            soundtrack =
                ExoPlayer.Builder(context).build().also { p ->
                    p.setAudioAttributes(
                        AudioAttributes.Builder()
                            .setUsage(C.USAGE_MEDIA)
                            .setContentType(C.AUDIO_CONTENT_TYPE_MUSIC)
                            .build(),
                        true,
                    )
                    p.setHandleAudioBecomingNoisy(true)
                    p.repeatMode = Player.REPEAT_MODE_ONE
                    p.volume = .12f
                    p.addListener(
                        object : Player.Listener {
                            override fun onPlayWhenReadyChanged(ready: Boolean, reason: Int) {
                                if (closed) return
                                if (
                                    !ready &&
                                        reason in
                                            listOf(Player.PLAY_WHEN_READY_CHANGE_REASON_AUDIO_FOCUS_LOSS, Player.PLAY_WHEN_READY_CHANGE_REASON_AUDIO_BECOMING_NOISY)
                                )
                                    pause(true)
                            }

                            override fun onPlaybackSuppressionReasonChanged(reason: Int) {
                                if (closed) return
                                focusSuppressed = reason != Player.PLAYBACK_SUPPRESSION_REASON_NONE
                                applyPause()
                            }
                        }
                    )
                    p.setMediaItem(
                        MediaItem.fromUri(
                            "asset:///web/assets/wrapped_story/audio/wrapped-background.mp3"
                        )
                    )
                    p.prepare()
                    p.playWhenReady = !paused
                }
            val factory = DataSource.Factory { NativeHttpSource(ui.api, scope) }
            preview =
                ExoPlayer.Builder(context)
                    .setMediaSourceFactory(
                        DefaultMediaSourceFactory(DefaultDataSource.Factory(context, factory))
                    )
                    .build()
                    .also { p ->
                        p.volume = .27f
                        p.addListener(
                            object : Player.Listener {
                                override fun onPlayerError(
                                    error: androidx.media3.common.PlaybackException
                                ) {
                                    soundtrack?.volume = .12f
                                    if (!previewFailureShown && !closed) {
                                        previewFailureShown = true
                                        ui.toast(
                                            "This audio preview is unavailable. You can continue watching your recap."
                                        )
                                    }
                                }
                            }
                        )
                    }
        }
        ui.app.mediaController.receive(
            JSONObject()
                .put("type", "controls")
                .put("canFavorite", false)
                .put("canShuffle", false)
                .put("canRepeat", false)
                .toString()
        )
        main.post(clock)
        applyPause()
    }

    private fun interval() =
        if (index == 3) maxOf(campaign.scenes[index].duration, minOf(5, songs.size) * campaign.previewMs)
        else campaign.scenes[index].duration

    override fun dispatchTouchEvent(event: MotionEvent): Boolean {
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                pressX = event.x
                pressY = event.y
                pressHeld = false
                trackingTouch = event.y in column.y + stage.top..column.y + stage.bottom
                if (trackingTouch && !touchesControl(stage, event.rawX, event.rawY))
                    main.postDelayed(hold, ViewConfiguration.getLongPressTimeout().toLong())
                else trackingTouch = false
            }
            MotionEvent.ACTION_MOVE -> if (abs(event.y - pressY) > dp(12) || abs(event.x - pressX) > dp(12)) {
                main.removeCallbacks(hold)
            }
            MotionEvent.ACTION_CANCEL, MotionEvent.ACTION_UP -> {
                main.removeCallbacks(hold)
                val dx = event.x - pressX
                val dy = event.y - pressY
                val navigate = event.actionMasked == MotionEvent.ACTION_UP && trackingTouch && !pressHeld &&
                    abs(dy) < dp(24) && (abs(dx) > dp(52) || pressX < width * .16f || pressX > width * .84f)
                trackingTouch = false
                if (holding) {
                    holding = false
                    applyPause()
                }
                if (navigate) {
                    val cancel = MotionEvent.obtain(event)
                    cancel.action = MotionEvent.ACTION_CANCEL
                    super.dispatchTouchEvent(cancel)
                    cancel.recycle()
                    go(if (abs(dx) > dp(52)) if (dx < 0) 1 else -1 else if (pressX < width / 2f) -1 else 1)
                    return true
                }
            }
        }
        super.dispatchTouchEvent(event)
        return true
    }

    private fun touchesControl(view: View, x: Float, y: Float): Boolean {
        if (!view.getGlobalVisibleRect(touchBounds) || !touchBounds.contains(x.toInt(), y.toInt())) return false
        if (view.isClickable || view is Button) return true
        if (view is android.view.ViewGroup) for (i in 0 until view.childCount) {
            if (touchesControl(view.getChildAt(i), x, y)) return true
        }
        return false
    }

    private val touchBounds = android.graphics.Rect()

    private fun go(direction: Int) {
        if (index == 9 && direction > 0) {
            summary()
            return
        }
        val target = (index + direction).coerceIn(0, 9)
        if (target == index) return
        index = target
        elapsed = 0
        last = 0
        previewSlot = -1
        previewGeneration++
        preview?.stop()
        soundtrack?.volume = .12f
        render(direction)
        publish()
    }

    private fun summary() {
        completed = true
        ui.hidePlayer()
        NativeWrapped(ui).open(year)
    }

    private fun render(direction: Int) {
        val palette = campaign.scenes[index]
        scene.index = index
        scene.invalidate()
        setBackgroundColor(palette.surface)
        repeatRows.clear()
        highlighted = -1
        counter = null
        lastCount = -1
        displayedPlays = -1
        playCounter = null
        mask = null
        maskComplete = false
        race = null
        chapterDirection = direction
        val short = resources.configuration.screenHeightDp <= 740
        stage.removeAllViews()
        val padding =
            if (short) 22
            else (resources.configuration.screenWidthDp * .07f).toInt().coerceIn(24, 38)
        val gap = if (short) 10 else 14
        val card =
            LinearLayout(context).apply {
                orientation = LinearLayout.VERTICAL
                gravity = Gravity.CENTER_VERTICAL
                setPadding(dp(padding), dp(padding), dp(padding), dp(padding))
                clipChildren = false
                clipToPadding = false
            }
        stage.addView(card, FrameLayout.LayoutParams(-1, -2))
        chapter = card
        fun add(
            value: String,
            size: Float,
            weight: Int = 400,
            color: Int = fg,
            line: Float = 1.5f,
        ): TextView {
            val view = text(value, size, weight, color)
            ui.design.lines(view, line)
            card.addView(
                view,
                LinearLayout.LayoutParams(-1, -2).apply {
                    if (card.childCount > 1) topMargin = dp(gap)
                },
            )
            return view
        }
        val kickers =
            listOf(
                "Aoede Wrapped ${data.optInt("year")}",
                "Time listened",
                "Your top song",
                "Top songs",
                "Top artists",
                "Top artist sprint",
                "Wrapped Party",
                "Wrapped Party",
                data.optJSONObject("artist_clip")?.optString("title") ?: "A message from Aoede",
                "Summary",
            )
        add("${(index + 1).toString().padStart(2, '0')}  /  ${kickers[index].uppercase()}", 11f, 700, palette.accent)
            .letterSpacing = .15f
        card.addView(View(context).apply { setBackgroundColor(palette.ink) }, LinearLayout.LayoutParams(dp(54), dp(3)).apply {
            topMargin = dp(8)
        })
        fun title(value: String, feature: Boolean = false) =
            add(
                    value,
                    if (feature) 38f else if (short) 42f else 51f,
                    700,
                    line = if (feature) 1.08f else .98f,
                )
                .apply { letterSpacing = -.045f; accessibilityHeadingCompat(this) }
        fun cover(path: String, size: Int, round: Boolean = false) =
            ImageView(context).apply {
                scaleType = ImageView.ScaleType.CENTER_CROP
                background = ui.design.shape(0x20ffffff, if (round) 999 else 18)
                clipToOutline = true
                outlineProvider = android.view.ViewOutlineProvider.BACKGROUND
                card.addView(
                    this,
                    LinearLayout.LayoutParams(dp(size), dp(size)).apply { topMargin = dp(gap) },
                )
                if (path.isNotBlank()) ui.artwork(this, path, loaded = { bitmap ->
                    if (index == 2 && mask === this) {
                        val sample = bitmap.getPixel(bitmap.width / 2, bitmap.height / 2)
                        setBackgroundColor(androidx.core.graphics.ColorUtils.blendARGB(palette.ink, sample, .45f))
                    }
                })
            }
        when (index) {
            0 -> {
                val logo = ImageView(context).apply {
                    setImageResource(R.mipmap.ic_launcher)
                    contentDescription = "Aoede"
                }
                card.addView(logo, LinearLayout.LayoutParams(dp(63), dp(63)).apply { topMargin = dp(16) })
                add(year.toString(), if (short) 99f else 125f, 800, palette.accent, .85f)
                    .letterSpacing = -.085f
                add(campaign.name, 14f, 700, palette.accent).letterSpacing = .08f
                val portrait = cover("/user/avatar/${NativeApi.encode(listener)}", 54, true)
                portrait.rotation = -8f
                title(listener.ifBlank { "Your year" })
            }
            1 -> {
                counter = add("", if (short) 86f else 108f, 800, palette.accent, .88f)
                    .apply { letterSpacing = -.09f; contentDescription = NativeWrapped.duration(minutes) }
                add("MINUTES LISTENED", 22f, 800, palette.accent)
                add("${java.text.NumberFormat.getIntegerInstance().format(playCount.toLong())} tracked listens", 17f, 700)
                if (minutes > 0) add("Equivalent to ${NativeWrapped.duration(minutes)} spent with music.", 15f, color = muted)
            }
            2 -> {
                val track = songs.firstOrNull()
                if (track == null) {
                    title("No top song yet", true)
                    add(
                        "Play more tracks and this slide will unlock with your #1.",
                        15.68f,
                        color = muted,
                    )
                } else {
                    val size = (resources.configuration.screenWidthDp * .61f).toInt().coerceIn(126, if (short) 185 else 255)
                    mask = cover(ui.artworkPath(track), size).apply {
                        rotation = -6f
                        elevation = dp(9).toFloat()
                    }
                    title(track.optString("title"), true)
                    add(
                        track.optString("artist"),
                        15.68f,
                        color = muted,
                    )
                    playCounter = add("", 33f, 800, palette.accent)
                }
            }
            3 -> {
                title("On repeat")
                if (songs.isEmpty()) add("No top songs yet.", 16f, color = muted)
                for ((i, track) in songs.take(5).withIndex()) entry(
                    card,
                    "#${i+1}",
                    track.optString("title"),
                    "${track.optString("artist")} · ${track.optInt("stream_count")} plays",
                    ui.artworkPath(track),
                    i,
                ).let(repeatRows::add)
                if (songs.isNotEmpty()) {
                    val save = ui.button("Save Top Songs", card) {}
                    save.setOnClickListener { NativeWrapped(ui).save(data, save) }
                }
            }
            4 -> {
                title(artists.firstOrNull()?.optString("artist") ?: "No top artists yet")
                if (artists.isNotEmpty()) {
                    val collage = LinearLayout(context).apply { clipChildren = false }
                    card.addView(collage, LinearLayout.LayoutParams(-1, dp(if (short) 82 else 113)).apply { topMargin = dp(12) })
                    for ((i, artist) in artists.withIndex()) collage.addView(
                        ImageView(context).apply {
                            scaleType = ImageView.ScaleType.CENTER_CROP
                            setBackgroundColor(palette.ink)
                            rotation = (i - 2) * 7f
                            if (artist.optString("artist_image").isNotBlank()) ui.artwork(this, artist.optString("artist_image"))
                            else setImageDrawable(NativeIcon("user", fg))
                        }, LinearLayout.LayoutParams(0, -1, if (i == 0) 1.65f else 1f).apply { marginEnd = dp(3) })
                }
                for ((i, artist) in artists.withIndex()) entry(
                    card,
                    "#${i+1}",
                    artist.optString("artist"),
                    "${artist.optInt("stream_count")} plays",
                    artist.optString("artist_image"),
                    i,
                )
            }
            5 -> {
                title("Artist race")
                race = WrappedArtistRace(ui, palette, data.optJSONArray("top_artist_sprint"), artists.firstOrNull())
                    .also { card.addView(it, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(gap) }) }
            }
            6,
            7 -> {
                title(if (index == 6) "Most listening time" else "Biggest repeaters")
                val rows =
                    NativeTrack.items(
                            party?.optJSONArray(
                                if (index == 6) "most_minutes_listened" else "biggest_repeaters"
                            )
                        )
                        .take(5)
                if (rows.isEmpty())
                    add(
                        if (index == 6)
                            "No party ranking yet. Ask everyone to listen more and come back later."
                        else
                            "No repeater ranking yet. Replays will appear here once data is stable.",
                        15.68f,
                        color = muted,
                    )
                if (rows.isNotEmpty()) {
                    val podium = LinearLayout(context).apply { gravity = Gravity.BOTTOM; clipChildren = false }
                    card.addView(podium, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(12) })
                    for (rank in listOf(1, 0, 2)) {
                        val row = rows.getOrNull(rank) ?: continue
                        val step = LinearLayout(context).apply {
                            orientation = LinearLayout.VERTICAL
                            gravity = Gravity.CENTER
                            setPadding(dp(3), dp(6), dp(3), dp(6))
                            setBackgroundColor(if (rank == 0) palette.accent else androidx.core.graphics.ColorUtils.setAlphaComponent(palette.ink, 95))
                        }
                        podium.addView(step, LinearLayout.LayoutParams(0, dp(if (rank == 0) 98 else 76), 1f).apply { marginEnd = dp(4) })
                        val name = row.optString("username")
                        val picture = ImageView(context).apply {
                            scaleType = ImageView.ScaleType.CENTER_CROP
                            background = ui.design.shape(palette.ink, 999)
                            clipToOutline = true
                        }
                        val size = dp(if (rank == 0) 43 else 30)
                        step.addView(picture, LinearLayout.LayoutParams(size, size))
                        ui.artwork(picture, "/user/avatar/${NativeApi.encode(name)}", targetDp = if (rank == 0) 43 else 30)
                        step.addView(text("${rank + 1}  $name", if (rank == 0) 14f else 11f, 800,
                            if (rank == 0) palette.surface else fg).apply {
                            maxLines = 1
                            ellipsize = TextUtils.TruncateAt.END
                        })
                    }
                }
                for ((i, row) in rows.withIndex()) entry(
                    card,
                    "#${i+1}",
                    row.optString("username"),
                    if (index == 6) NativeWrapped.duration(row.optDouble("minutes_listened", 0.0))
                    else "${row.optInt("stream_count")} plays",
                    "/user/avatar/${NativeApi.encode(row.optString("username"))}",
                    i,
                    true,
                )
            }
            8 -> {
                title("For the record")
                add(
                    data.optJSONObject("artist_clip")?.optString("message").orEmpty()
                        .ifBlank { "Thank you for listening with Aoede." },
                    if (short) 25f else 33f,
                    700,
                    color = fg,
                    line = 1.2f,
                )
            }
            9 -> {
                title("$listener / $year")
                add("${NativeWrapped.duration(minutes)} listened   ·   $playCount tracked listens", 17f, 700, palette.accent)
                val columns = LinearLayout(context)
                card.addView(columns, LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(gap) })
                for ((label, values) in listOf("TOP ARTISTS" to artists.map { it.optString("artist") },
                    "TOP SONGS" to songs.take(5).map { it.optString("title") })) {
                    val col = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL; setPadding(0, 0, dp(8), 0) }
                    columns.addView(col, LinearLayout.LayoutParams(0, -2, 1f))
                    col.addView(text(label, 11f, 800, palette.accent))
                    if (values.isEmpty()) col.addView(text("No data", 15f))
                    values.forEachIndexed { i, value -> col.addView(text("${i + 1}  $value", 15f, 700).apply {
                        maxLines = 2
                        ellipsize = TextUtils.TruncateAt.END
                        setPadding(0, dp(7), 0, 0)
                    }) }
                }
                val poster = WrappedPoster(ui, palette, year, listener, NativeWrapped.duration(minutes), playCount, artists, songs)
                for ((label, square) in listOf("Share portrait PNG" to false, "Share square PNG" to true)) {
                    val action = ui.button(label, card) {}
                    action.setOnClickListener {
                        action.isEnabled = false
                        pause(true)
                        poster.share(square, { !closed && scope == ui.api.scope }) { ok ->
                            action.isEnabled = true
                            if (!ok) ui.toast("Could not share the Wrapped image.")
                        }
                    }
                }
                val save = ui.button("Save Top Songs", card) {}
                save.background = ui.design.touch(fg, 10, true)
                save.setTextColor(0xff111111.toInt())
                save.isEnabled = songs.isNotEmpty()
                save.setOnClickListener { NativeWrapped(ui).save(data, save) }
                ui.button("Summary", card) { summary() }.setTextColor(fg)
            }
        }
        previous.isEnabled = index > 0
        previous.alpha = if (index > 0) 1f else .4f
        next.contentDescription = if (index == 9) "Open summary" else "Next slide"
        progress.removeAllViews()
        repeat(10) { i ->
            val segment =
                FrameLayout(context).apply { background = ui.design.shape(0x55ffffff, 0) }
            segment.addView(
                View(context).apply {
                    tag = "fill"
                    setBackgroundColor(palette.accent)
                    pivotX = 0f
                    scaleX = if (i < index) 1f else 0f
                },
                LayoutParams(-1, -1),
            )
            progress.addView(
                segment,
                LinearLayout.LayoutParams(0, dp(2), 1f).apply { if (i > 0) marginStart = dp(5) },
            )
        }
        stage.scrollTo(0, 0)
        animateScene()
        preloadNext()
    }

    private fun preloadNext() {
        val chapter = index
        val paths = when (chapter) {
            1 -> songs.take(1).map(ui::artworkPath)
            2 -> songs.take(5).map(ui::artworkPath)
            3 -> artists.map { it.optString("artist_image") }
            4 -> NativeTrack.items(data.optJSONArray("top_artist_sprint")).firstOrNull()
                ?.let { NativeTrack.items(it.optJSONArray("artists")) }.orEmpty().take(5)
                .map { it.optString("artist_image") }
            else -> emptyList()
        }
        paths.filter { it.isNotBlank() }.distinct().forEach { path ->
            ui.api.artwork.load(path, if (chapter == 1) 512 else 128, { !closed && scope == ui.api.scope && index == chapter }) {}
        }
    }

    private fun accessibilityHeadingCompat(view: View) {
        androidx.core.view.ViewCompat.setAccessibilityHeading(view, true)
    }

    private fun animateScene() {
        val time = if (reduced) 1.6f else elapsed / 1000f
        scene.phase = time
        if (!reduced || elapsed == 0L) scene.invalidate()
        val entry = WrappedCampaign.ease(time / .65f)
        chapter?.let { card ->
            card.alpha = entry
            card.translationX = (1f - entry) * dp(21) * chapterDirection
            for (i in 0 until card.childCount) {
                val child = card.getChildAt(i)
                val order = if (index == 3) (card.childCount - 1 - i).coerceAtMost(5) else i
                val reveal = WrappedCampaign.ease((time - (order * .095f).coerceAtMost(.62f)) / .66f)
                child.alpha = reveal
                child.translationY = (1f - reveal) * dp(if (index == 8) 22 else 13)
            }
        }
        mask?.takeUnless { maskComplete }?.let { cover ->
            val reveal = WrappedCampaign.ease((time - .2f) / .95f)
            if (cover.width > 0 && cover.height > 0) {
                val width = (cover.width * reveal).toInt()
                maskBounds.set(0, 0, width, cover.height)
                cover.clipBounds = if (reveal >= 1f) null else maskBounds
                maskComplete = reveal >= 1f
            }
            cover.rotation = -6f - (1 - reveal) * 20f
            cover.rotationY = (1 - reveal) * -36f
        }
        counter?.let { view ->
            val count = (minutes * if (reduced) 1f else WrappedCampaign.ease(time / 1.9f)).roundToInt()
            if (count != lastCount) {
                lastCount = count
                view.text = numberFormat.format(count.toLong())
            }
        }
        playCounter?.let {
            val count = ((songs.firstOrNull()?.optInt("stream_count") ?: 0)
                * if (reduced) 1f else WrappedCampaign.ease((time - .2f) / 1.3f)).roundToInt()
            if (count != displayedPlays) {
                displayedPlays = count
                it.text = "${numberFormat.format(count.toLong())} plays"
            }
        }
        if (index == 3 && repeatRows.isNotEmpty()) {
            val slot = (repeatRows.lastIndex - (elapsed / campaign.previewMs).toInt()).coerceAtLeast(0)
            if (slot != highlighted) {
                repeatRows.getOrNull(highlighted)?.setBackgroundColor(0)
                repeatRows[slot].setBackgroundColor(0x42cfaeff)
                highlighted = slot
            }
        }
        race?.tick(elapsed, interval(), reduced)
    }


    private fun entry(
        parent: LinearLayout,
        rank: String,
        title: String,
        detail: String,
        artwork: String,
        order: Int,
        avatar: Boolean = false,
    ): View {
        val row =
            LinearLayout(context).apply {
                gravity = Gravity.CENTER_VERTICAL
                setPadding(0, dp(5), 0, dp(5))
            }
        parent.addView(
            row,
            LinearLayout.LayoutParams(-1, -2).apply { topMargin = dp(if (order == 0) 12 else 3) },
        )
        row.addView(text(rank, 14f, color = muted), LinearLayout.LayoutParams(dp(32), -2))
        val image =
            ImageView(context).apply {
                scaleType = ImageView.ScaleType.CENTER_CROP
                background = ui.design.shape(0x20ffffff, if (avatar) 999 else 9)
                clipToOutline = true
                outlineProvider = android.view.ViewOutlineProvider.BACKGROUND
            }
        row.addView(image, LinearLayout.LayoutParams(dp(36), dp(36)).apply { marginEnd = dp(12) })
        if (artwork.isNotBlank()) ui.artwork(image, artwork)
        else image.setImageDrawable(NativeIcon("user", fg))
        val copy = LinearLayout(context).apply { orientation = LinearLayout.VERTICAL }
        row.addView(copy, LinearLayout.LayoutParams(0, -2, 1f))
        copy.addView(text(title, 17f, 700).apply {
            maxLines = 2
            ellipsize = TextUtils.TruncateAt.END
        })
        copy.addView(text(detail, 13f, color = muted))
        parent.addView(
            View(context).apply { setBackgroundColor(border) },
            LinearLayout.LayoutParams(-1, dp(1)),
        )
        return row
    }

    private fun updateProgress() {
        if (index < progress.childCount)
            (progress.getChildAt(index) as FrameLayout).getChildAt(0).scaleX =
                (elapsed.toFloat() / interval()).coerceIn(0f, 1f)
    }

    private fun sample() {
        if (index == 0) {
            if (previewSlot == -1 && elapsed < campaign.introMs && !reduced) {
                previewSlot = 0
                preview?.apply {
                    volume = .32f
                    setMediaItem(MediaItem.fromUri("asset:///web/assets/wrapped_story/audio/light-transition.mp3"), elapsed)
                    prepare()
                    playWhenReady = !paused
                }
            }
            if (elapsed >= campaign.introMs && previewSlot == 0) {
                previewSlot = 1
                preview?.stop()
            }
            val t = (elapsed.toFloat() / campaign.introMs).coerceIn(0f, 1f)
            soundtrack?.volume = .12f * t
            preview?.volume = .32f * (1f - t)
            return
        }
        if (index != 2 && index != 3) {
            if (previewSlot == -1 && elapsed < 130 && !reduced) {
                previewSlot = 0
                preview?.apply {
                    volume = .17f
                    setMediaItem(MediaItem.fromUri("asset:///web/assets/wrapped_story/audio/light-transition.mp3"), 0L)
                    prepare()
                    playWhenReady = !paused
                }
            }
            if (previewSlot == 0) {
                preview?.volume = .17f * (1f - elapsed / 540f).coerceIn(0f, 1f)
                if (elapsed >= 540L) {
                    previewSlot = -2
                    preview?.stop()
                }
            }
            return
        }
        val count = minOf(5, songs.size)
        if (count == 0) return
        if (index == 3 && elapsed >= count * campaign.previewMs) {
            if (previewSlot >= 0) {
                previewSlot = -2
                preview?.stop()
            }
            soundtrack?.volume = .12f
            return
        }
        val offset = if (index == 3) elapsed % campaign.previewMs else elapsed
        val slot = if (index == 3) (count - 1 - (elapsed / campaign.previewMs).toInt()).coerceAtLeast(0) else 0
        val length = if (index == 3) campaign.previewMs else minOf(interval(), campaign.previewMs)
        val envelope = minOf(offset.toFloat() / campaign.attackMs, (length - offset).toFloat() / campaign.releaseMs)
            .coerceIn(0f, 1f)
        val ready = preview?.playbackState == Player.STATE_READY
        soundtrack?.volume = .12f - if (ready) .075f * envelope else 0f
        preview?.volume = (.28f * envelope * previewGain).coerceIn(0f, .52f)
        if (index == 2 && elapsed >= length) {
            if (previewSlot == 0) {
                previewSlot = -2
                preview?.stop()
            }
            return
        }
        if (slot == previewSlot) return
        previewSlot = slot
        val origin = ui.api.origin ?: return
        val track = songs.getOrNull(slot) ?: return
        val id = NativeTrack.localId(track)
        previewGain = gains[id] ?: 1f
        val generation = ++previewGeneration
        if (id !in gains) {
            ui.api.execute({ ui.api.request("/api/track/$id/gain") }) { result, error ->
                if (!closed && scope == ui.api.scope && error == null && result is JSONObject) {
                    val gain = NativeAudioProcessor.replayGain(result.optDouble("gain_db", 0.0), result.optDouble("peak", 1.0))
                    gains[id] = gain
                    if (generation == previewGeneration) previewGain = gain
                }
            }
        }
        preview?.apply {
            val duration = track.optDouble("duration", 0.0)
            val start =
                if (duration.isFinite() && duration > 18)
                    (maxOf(0.0, duration - 12.0) * .4 * 1000).toLong()
                else 0L
            setMediaItem(
                MediaItem.fromUri(
                    origin.rule + "/api/stream/${NativeTrack.localId(track)}"
                ),
                start + offset,
            )
            prepare()
            playWhenReady = !paused
        }
    }

    private fun pause(value: Boolean) {
        userPaused = value
        applyPause()
    }

    fun foreground(value: Boolean) {
        foreground = value
        applyPause()
    }

    fun saveState() =
        android.os.Bundle().apply {
            putInt("slide", index)
            putLong("elapsed", elapsed)
            putBoolean("paused", userPaused)
        }

    private fun applyPause() {
        last = 0
        soundtrack?.playWhenReady = !userPaused && !holding && foreground
        preview?.playWhenReady = !paused && previewSlot >= 0
        toggle.text = if (paused) "play" else "pause"
        toggle.contentDescription = if (paused) "Resume story" else "Pause story"
        publish()
    }

    private fun publish() {
        if (closed || scope != ui.api.scope) return
        if (!paused) ui.app.mediaController.receive(JSONObject().put("type", "resume").toString())
        ui.app.mediaController.updateState(if (paused) "paused" else "playing", elapsed, interval())
    }

    private fun releaseAudio() {
        preview?.release()
        preview = null
        soundtrack?.release()
        soundtrack = null
    }

    override fun onDetachedFromWindow() {
        if (scope == ui.api.scope) progressStore.edit().apply {
            if (completed) remove(progressKey)
            else if (elapsed > 0 || index > 0) putString(progressKey, JSONObject().put("slide", index)
                .put("elapsed", elapsed.coerceAtMost(interval() - 150)).put("paused", userPaused).toString())
        }.apply()
        closed = true
        removeCallbacks(clock)
        main.removeCallbacksAndMessages(null)
        releaseAudio()
        ui.player.endPresentation(transport)
        super.onDetachedFromWindow()
    }

}
