package com.aoede.twa

import android.graphics.Color
import android.graphics.Typeface
import android.text.TextUtils
import android.view.Gravity
import android.view.View
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import org.json.JSONArray
import org.json.JSONObject
import java.text.DateFormatSymbols

internal class WrappedArtistRace(
    private val ui: NativeUi,
    private val palette: WrappedCampaign.Scene,
    data: JSONArray?,
    private val winner: JSONObject?,
) : LinearLayout(ui.activity) {
    private val months = DateFormatSymbols().shortMonths
    private val ranks = List(12) { month ->
        val entry = NativeTrack.items(data).firstOrNull { it.optInt("month") == month + 1 }
        NativeTrack.items(entry?.optJSONArray("artists")).take(5)
    }
    private val maxSeconds = ranks.flatten().maxOfOrNull { it.optDouble("played_seconds", 0.0) }
        ?.takeIf { it.isFinite() && it > 0 } ?: 1.0
    private val monthLabel = label(27f)
    private val markers = LinearLayout(context)
    private val rows = List(5) { createRow() }
    private var monthIndex = -1
    private var previousRanks = emptyMap<String, Pair<Int, Float>>()

    init {
        orientation = VERTICAL
        monthLabel.accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE
        addView(monthLabel)
        for (i in 0..11) markers.addView(label(11f).apply {
            text = (i + 1).toString()
            contentDescription = months[i]
            gravity = Gravity.CENTER
        }, LayoutParams(0, ui.dp(32), 1f))
        addView(markers)
        for (row in rows) addView(row.root, LayoutParams(-1, ui.dp(47)))
        tick(0L, 22000L, false)
    }

    private fun label(size: Float) = TextView(context).apply {
        textSize = size
        setTextColor(Color.WHITE)
        typeface = Typeface.create("sans-serif-condensed", Typeface.BOLD)
        maxLines = 1
        ellipsize = TextUtils.TruncateAt.END
        includeFontPadding = false
    }

    private class Row(val root: FrameLayout, val band: View, val rank: TextView, val image: ImageView, val name: TextView, val value: TextView) {
        var from = 0f
        var to = 0f
        var shift = 0f
    }

    private fun createRow(): Row {
        val root = FrameLayout(context)
        val bar = View(context).apply {
            setBackgroundColor(palette.ink)
            pivotX = 0f
            alpha = .35f
            scaleX = 0f
        }
        root.addView(bar, FrameLayout.LayoutParams(-1, ui.dp(42), Gravity.CENTER_VERTICAL))
        val row = LinearLayout(context).apply {
            gravity = Gravity.CENTER_VERTICAL
            setPadding(ui.dp(8), 0, ui.dp(8), 0)
        }
        root.addView(row, FrameLayout.LayoutParams(-1, -1))
        val rank = label(13f)
        val image = ImageView(context).apply { scaleType = ImageView.ScaleType.CENTER_CROP }
        val name = label(17f)
        val value = label(13f)
        row.addView(rank, LayoutParams(ui.dp(22), -2))
        row.addView(image, LayoutParams(ui.dp(31), ui.dp(31)).apply { marginEnd = ui.dp(8) })
        row.addView(name, LayoutParams(0, -2, 1f))
        row.addView(value)
        return Row(root, bar, rank, image, name, value)
    }

    fun tick(elapsed: Long, length: Long, reduced: Boolean) {
        val step = (length - 2600L).coerceAtLeast(12000L) / 12L
        val month = (elapsed / step).toInt().coerceIn(0, 12)
        val blend = if (reduced) 1f else WrappedCampaign.ease((elapsed % step) / 560f)
        if (month != monthIndex) {
            monthIndex = month
            val entries = if (month == 12) listOfNotNull(winner) else ranks[month]
            monthLabel.text = when {
                month == 12 -> if (winner == null) "No annual leader yet" else "Your artist of the year"
                entries.isEmpty() -> "${months[month]} · No listening data"
                else -> months[month]
            }
            for (i in 0..11) (markers.getChildAt(i) as TextView).apply {
                setTextColor(if (i == month) palette.surface else palette.accent)
                setBackgroundColor(if (i == month) palette.accent else Color.TRANSPARENT)
            }
            val nextRanks = mutableMapOf<String, Pair<Int, Float>>()
            rows.forEachIndexed { index, row ->
                val artist = entries.getOrNull(index)
                row.root.visibility = if (artist == null) GONE else VISIBLE
                val name = artist?.optString("artist").orEmpty()
                val previous = previousRanks[name]
                row.from = previous?.second ?: 0f
                row.shift = previous?.let { (it.first - index) * ui.dp(47).toFloat() } ?: ui.dp(12).toFloat()
                val seconds = artist?.optDouble("played_seconds", 0.0)?.takeIf { it.isFinite() } ?: 0.0
                row.to = if (month == 12 && artist != null) 1f else (seconds / maxSeconds).toFloat().coerceIn(0f, 1f)
                row.rank.text = "${index + 1}"
                row.name.text = name
                if (artist != null) nextRanks[name] = index to row.to
                row.value.text = artist?.let { "${it.optInt("stream_count")} plays" }.orEmpty()
                row.image.tag = null
                row.image.setImageDrawable(NativeIcon("user", palette.accent))
                artist?.optString("artist_image")?.takeIf { it.isNotBlank() }?.let {
                    ui.artwork(row.image, it, targetDp = 31)
                }
            }
            previousRanks = nextRanks
        }
        rows.forEach { row ->
            if (row.root.visibility == VISIBLE) {
                val transition = if (month == 12) 1f else blend
                row.band.scaleX = row.from + (row.to - row.from) * transition
                row.root.translationY = (1 - transition) * row.shift
                row.root.alpha = .56f + transition * .44f
            }
        }
    }
}
