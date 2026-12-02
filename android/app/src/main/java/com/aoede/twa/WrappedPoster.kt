package com.aoede.twa

import android.content.ClipData
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Typeface
import android.os.Handler
import android.os.Looper
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors

internal class WrappedPoster(
    private val ui: NativeUi,
    private val scene: WrappedCampaign.Scene,
    private val year: Int,
    private val username: String,
    private val listened: String,
    private val plays: Int,
    private val artists: List<JSONObject>,
    private val songs: List<JSONObject>,
) {
    companion object {
        private val executor = Executors.newSingleThreadExecutor()
    }

    private fun render(height: Int): Bitmap {
        val bitmap = Bitmap.createBitmap(1080, height, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(bitmap)
        WrappedArtwork().draw(canvas, 1080f, height.toFloat(), scene, .6f, .5f)
        val paint = Paint(Paint.ANTI_ALIAS_FLAG)
        val scale = if (height == 1080) 1f else 1.24f
        fun label(value: String, x: Float, y: Float, size: Float, width: Float = 936f, accent: Boolean = false) {
            paint.typeface = Typeface.create("sans-serif-condensed", Typeface.BOLD)
            paint.color = if (accent) scene.accent else 0xfffcf4ff.toInt()
            paint.textSize = size
            val line = value.replace(Regex("[\\r\\n]+"), " ")
            val count = paint.breakText(line, true, width - paint.measureText("…"), null)
            val end = if (count > 0 && count < line.length && Character.isHighSurrogate(line[count - 1])) count - 1 else count
            canvas.drawText(if (paint.measureText(line) <= width) line else line.take(end) + "…", x, y, paint)
        }

        paint.color = scene.ink
        canvas.drawRect(70f, 76f, 1008f, 92f, paint)
        label("AOEDE / WRAPPED", 70f, 156f * scale, 42f, accent = true)
        label(year.toString(), 57f, 342f * scale, 212f, accent = true)
        label(username, 70f, 426f * scale, 65f)
        label(listened, 70f, 533f * scale, 67f, 472f, true)
        label(java.text.NumberFormat.getIntegerInstance().format(plays.toLong()), 580f, 533f * scale, 67f, 421f, true)
        label("TIME LISTENED", 70f, 570f * scale, 27f)
        label("TRACKED LISTENS", 580f, 570f * scale, 27f)
        label("TOP ARTISTS", 70f, 668f * scale, 35f, accent = true)
        label("TOP SONGS", 580f, 668f * scale, 35f, accent = true)
        val rowHeight = if (height == 1080) 58f else 116f
        for (i in 0..4) {
            val y = 618f * scale + 107f + i * rowHeight
            artists.getOrNull(i)?.let { label("${i + 1}  ${it.optString("artist")}", 70f, y, 36f, 472f) }
            songs.getOrNull(i)?.let { label("${i + 1}  ${it.optString("title")}", 580f, y, 36f, 421f) }
        }
        if (artists.isEmpty()) label("No artists yet", 70f, 795f * scale, 32f, 472f)
        if (songs.isEmpty()) label("No songs yet", 580f, 795f * scale, 32f, 421f)
        label("THE SHAPE OF YOUR SOUND", 70f, height - 58f, 29f, accent = true)
        return bitmap
    }

    fun share(square: Boolean, current: () -> Boolean, done: (Boolean) -> Unit) {
        val app = ui.activity.applicationContext
        executor.execute {
            val result = runCatching {
                val directory = File(app.cacheDir, "wrapped").apply { mkdirs() }
                val cutoff = System.currentTimeMillis() - 24 * 60 * 60 * 1000L
                directory.listFiles()?.forEach { if (it.lastModified() < cutoff) it.delete() }
                val file = File.createTempFile("aoede-$year-", ".png", directory)
                val image = render(if (square) 1080 else 1920)
                try {
                    file.outputStream().use { check(image.compress(Bitmap.CompressFormat.PNG, 100, it)) }
                } finally {
                    image.recycle()
                }
                FileProvider.getUriForFile(app, "${app.packageName}.wrapped", file)
            }
            Handler(Looper.getMainLooper()).post {
                if (!current()) return@post
                val uri = result.getOrNull()
                if (uri == null) done(false)
                else done(runCatching {
                    val send = Intent(Intent.ACTION_SEND).apply {
                        type = "image/png"
                        putExtra(Intent.EXTRA_STREAM, uri)
                        clipData = ClipData.newRawUri("Aoede Wrapped", uri)
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    }
                    ui.activity.startActivity(Intent.createChooser(send, "Share Aoede Wrapped"))
                }.isSuccess)
            }
        }
    }
}

class WrappedFileProvider : FileProvider()
