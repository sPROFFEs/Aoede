package com.aoede.twa

import android.content.Context
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.view.View
import org.json.JSONObject
import kotlin.math.*

internal class WrappedCampaign private constructor(private val config: JSONObject) {
    class Scene(spec: JSONObject) {
        val surface = Color.parseColor(spec.getString("surface"))
        val accent = Color.parseColor(spec.getString("accent"))
        val ink = Color.parseColor(spec.getString("ink"))
        val duration = spec.getLong("ms")
        val motif = spec.getString("motif")
    }

    val name = config.getString("name")
    val introMs = config.getLong("introMs")
    val previewMs = config.getLong("previewMs")
    val attackMs = config.getLong("attackMs")
    val releaseMs = config.getLong("releaseMs")
    val scenes = config.getJSONArray("scenes").let { json ->
        List(json.length()) { Scene(json.getJSONObject(it)) }
    }

    companion object {
        fun load(context: Context, year: Int): WrappedCampaign {
            val root = context.assets.open("web/assets/wrapped_story/campaigns.json").bufferedReader().use {
                JSONObject(it.readText())
            }
            val key = root.getJSONObject("years").optString(year.toString(), root.getString("default"))
            return WrappedCampaign(root.getJSONObject("campaigns").getJSONObject(key))
        }

        fun ease(value: Float): Float = 1f - (1f - value.coerceIn(0f, 1f)).pow(3)
    }
}

/** Draws in a normalized poster space so the background and export use the same primitives. */
internal class WrappedArtwork {
    private val paint = Paint(Paint.ANTI_ALIAS_FLAG)
    private val path = Path()
    private val oval = RectF()
    private val noise = FloatArray(240).also { points ->
        val generator = java.util.Random(721)
        for (i in points.indices) points[i] = generator.nextFloat()
    }
    private val sinTheta = FloatArray(49) { sin(it * PI.toFloat() / 24f) }
    private val cosTheta = FloatArray(49) { cos(it * PI.toFloat() / 24f) }

    fun draw(canvas: Canvas, width: Float, height: Float, scene: WrappedCampaign.Scene, time: Float, density: Float) {
        if (width <= 0f || height <= 0f) return
        canvas.drawColor(scene.surface)
        canvas.save()
        canvas.scale(width / 400f, height / 800f)
        paint.color = scene.ink
        paint.strokeWidth = 1.1f
        val wave = sin(time * 1.55f)
        val orbit = scene.motif == "orbit" || scene.motif == "repeat" || scene.motif == "contour"
        when {
            orbit -> {
                paint.style = Paint.Style.STROKE
                val count = if (scene.motif == "contour") (12 + density * 12).toInt() else 22
                val centerX = if (scene.motif == "orbit") 313f else 365f
                val centerY = if (scene.motif == "repeat") 548f else 258f
                for (j in 0 until count) {
                    paint.alpha = 40 + j % 4 * 13
                    path.rewind()
                    val radius = 30f + 12.5f * j
                    for (i in sinTheta.indices) {
                        val shape = 1f + .18f * sinTheta[i] * cosTheta[i] + .1f * wave * cosTheta[i]
                        val x = centerX + radius * shape * cosTheta[i]
                        val y = centerY + radius * shape * sinTheta[i] * .72f
                        if (i == 0) path.moveTo(x, y) else path.lineTo(x, y)
                    }
                    path.close()
                    canvas.drawPath(path, paint)
                }
            }
            scene.motif == "race" || scene.motif == "podium" -> {
                paint.style = Paint.Style.FILL
                for (i in 0..15) {
                    paint.alpha = 12 + i % 4 * 9
                    val offset = i * 27f + wave * 10
                    canvas.drawRect(offset, 590f - i % 5 * 16, offset + 12f, 800f, paint)
                }
            }
            scene.motif == "ribbon" || scene.motif == "print" -> {
                paint.style = Paint.Style.STROKE
                for (i in 0..17) {
                    paint.alpha = 30 + i % 3 * 15
                    path.rewind()
                    path.moveTo(-20f, 540f + i * 10)
                    path.cubicTo(100f, 780f - wave * 105, 271f, 470f + i * 12, 424f, 620f + i * 13)
                    canvas.drawPath(path, paint)
                }
            }
            else -> {
                paint.style = Paint.Style.STROKE
                canvas.rotate(-17f + wave * 5, 328f, 345f)
                for (i in 0..14) {
                    paint.alpha = 25 + i % 3 * 15
                    oval.set(224f - i * 13, 144f - i * 8, 427f + i * 13, 520f + i * 14)
                    canvas.drawRect(oval, paint)
                }
                canvas.rotate(17f - wave * 5, 328f, 345f)
            }
        }
        paint.style = Paint.Style.FILL
        paint.color = Color.WHITE
        paint.alpha = 32
        for (i in noise.indices step 2) canvas.drawPoint(noise[i] * 400, noise[i + 1] * 800, paint)
        canvas.restore()
    }
}

internal class WrappedBackdrop(context: Context, private val campaign: WrappedCampaign) : View(context) {
    private val artwork = WrappedArtwork()
    var index = 0
    var phase = 0f
    var density = 0f

    override fun onDraw(canvas: Canvas) =
        artwork.draw(canvas, width.toFloat(), height.toFloat(), campaign.scenes[index], phase, density)
}
