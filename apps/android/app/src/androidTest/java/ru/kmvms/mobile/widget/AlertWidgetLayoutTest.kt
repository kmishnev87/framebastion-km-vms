package ru.kmvms.mobile.widget

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Rect
import android.graphics.RectF
import android.graphics.drawable.BitmapDrawable
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.widget.RemoteViews
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.R
import android.widget.TextView
import android.content.res.Configuration
import android.widget.ImageView
import java.io.File
import java.util.Locale
import kotlin.math.roundToInt

@RunWith(AndroidJUnit4::class)
class AlertWidgetLayoutTest {
    // Exclude the transparent edges of the PNGs and the font's unused line height.
    private fun bounds(root: ViewGroup, view: View): RectF {
        val rect = Rect(0, 0, view.width, view.height)
        root.offsetDescendantRectToMyCoords(view, rect)
        return RectF(rect)
    }

    private fun visibleArtwork(root: ViewGroup, image: ImageView): RectF {
        val drawable = image.drawable
        val bitmap = (drawable as? BitmapDrawable)?.bitmap ?: Bitmap.createBitmap(128, 128, Bitmap.Config.ARGB_8888).also {
            val saved = Rect(drawable.bounds)
            drawable.setBounds(0, 0, it.width, it.height)
            drawable.draw(Canvas(it))
            drawable.bounds = saved
        }
        var left = bitmap.width
        var right = -1
        var top = bitmap.height
        var bottom = -1
        for (y in 0 until bitmap.height) {
            for (x in 0 until bitmap.width) if (bitmap.getPixel(x, y) ushr 24 > 64) {
                left = minOf(left, x)
                right = maxOf(right, x)
                top = minOf(top, y)
                bottom = y
            }
        }
        val xScale = image.drawable.intrinsicWidth.toFloat() / bitmap.width
        val yScale = image.drawable.intrinsicHeight.toFloat() / bitmap.height
        return RectF(left * xScale, top * yScale, (right + 1) * xScale, (bottom + 1) * yScale).apply {
            image.imageMatrix.mapRect(this)
            val box = bounds(root, image)
            offset(box.left + image.paddingLeft, box.top + image.paddingTop)
        }
    }

    private fun visibleText(root: ViewGroup, view: TextView): RectF {
        val text = view.text.toString()
        val ink = Rect().apply { view.paint.getTextBounds(text, 0, text.length, this) }
        val box = bounds(root, view)
        return RectF(ink).apply {
            offset(box.left + view.compoundPaddingLeft + view.layout.getLineLeft(0), box.top + view.baseline)
        }
    }

    @Test fun actualNumeralHeightBalancesBothIconsWithoutDisplacingThePlus() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        instrumentation.runOnMainSync {
            val base = instrumentation.targetContext
            for (dpi in listOf(160, 240, 320, 420, 480)) for (scale in listOf(1f, 2f))
            for (width in listOf(110, 126, 150, 180)) for (number in listOf("0", "12", "99")) {
                val context = base.createConfigurationContext(Configuration(base.resources.configuration).apply {
                    fontScale = scale
                    densityDpi = dpi
                })
                val density = context.resources.displayMetrics.density
                val root = RemoteViews(context.packageName, R.layout.alert_widget_count).apply {
                    setTextViewText(R.id.alert_widget_count, number)
                    setViewVisibility(R.id.alert_widget_count_plus, if (number == "99") View.VISIBLE else View.INVISIBLE)
                }.apply(context, null) as ViewGroup
                val w = (width * density).roundToInt()
                val h = (90 * density).toInt()
                root.measure(View.MeasureSpec.makeMeasureSpec(w, View.MeasureSpec.EXACTLY), View.MeasureSpec.makeMeasureSpec(h, View.MeasureSpec.EXACTLY))
                root.layout(0, 0, w, h)
                val count = root.findViewById<TextView>(R.id.alert_widget_count)
                val suffix = root.findViewById<TextView>(R.id.alert_widget_count_plus)
                val bell = visibleArtwork(root, root.findViewById(R.id.alert_widget_bell))
                val liveImage = root.findViewById<ImageView>(R.id.alert_widget_live_icon)
                val live = visibleArtwork(root, liveImage)
                val digits = visibleText(root, count)
                val right = bounds(root, root.findViewById(R.id.alert_widget_count_area))
                val liveTarget = bounds(root, root.findViewById(R.id.alert_widget_live))
                val detail = "$number dpi=$dpi scale=$scale width=$width: digits=$digits, live=$live, plus=${visibleText(root, suffix)}, count target=$right, text size=${count.textSize / density}dp"
                val original = (context.getDrawable(R.drawable.kmvms_menu_live) as BitmapDrawable).bitmap
                assertTrue(detail, (liveImage.drawable as BitmapDrawable).bitmap.sameAs(original))
                assertEquals(detail, bell.top, live.top, .65f * density)
                assertEquals(detail, bell.bottom, live.bottom, .65f * density)
                assertTrue(detail, digits.height() >= minOf(bell.height(), live.height()) - 6f * density)
                assertTrue(detail, digits.height() <= maxOf(bell.height(), live.height()) + 6f * density)
                assertTrue(detail, count.textSize >= 26f * density - 1f && count.textSize <= 34f * density + 1f)
                if (width >= 126 || number.length == 1) assertEquals(detail, 34f * density, count.textSize, 1f)
                assertEquals(detail, 1f, count.textScaleX, 0.001f)
                assertTrue(detail, count.paint.measureText(number) <= count.width + .5f)
                assertEquals(detail, 0, count.layout.getEllipsisCount(0))
                assertTrue(detail, live.left >= liveTarget.left - 1f && live.right <= liveTarget.right + 1f)
                assertTrue(detail, digits.left >= right.left - 1f && digits.left >= live.right - .5f)
                if (number == "99") {
                    val plus = visibleText(root, suffix)
                    assertTrue(detail, plus.left >= digits.right - .5f && plus.right <= right.right)
                }
            }
        }
    }

    @Test fun bottomServerNameAndThreeZonesStillFitAtMinimumWidthInAllLanguages() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        instrumentation.runOnMainSync {
            val base = instrumentation.targetContext
            for (language in listOf("ru", "en", "zh-CN")) for (scale in listOf(1f, 1.3f, 1.6f, 2f)) {
                val context = base.createConfigurationContext(Configuration(base.resources.configuration).apply {
                    setLocale(Locale.forLanguageTag(language)); fontScale = scale
                })
                val density = context.resources.displayMetrics.density
                for (width in listOf(110, 126, 180)) {
                    val root = RemoteViews(context.packageName, R.layout.alert_widget_count).apply {
                        setTextViewText(R.id.alert_widget_server, "Дача")
                    }.apply(context, null) as ViewGroup
                    root.measure(View.MeasureSpec.makeMeasureSpec((width * density).toInt(), View.MeasureSpec.EXACTLY),
                        View.MeasureSpec.makeMeasureSpec((100 * density).toInt(), View.MeasureSpec.EXACTLY))
                    root.layout(0, 0, root.measuredWidth, root.measuredHeight)
                    val server = root.findViewById<TextView>(R.id.alert_widget_server)
                    val settings = root.findViewById<View>(R.id.alert_widget_settings)
                    val live = root.findViewById<View>(R.id.alert_widget_live)
                    val count = root.findViewById<View>(R.id.alert_widget_count_area)
                    val icon = bounds(root, root.findViewById(R.id.alert_widget_live_icon))
                    val artwork = visibleArtwork(root, root.findViewById(R.id.alert_widget_live_icon))
                    val bell = bounds(root, root.findViewById(R.id.alert_widget_bell))
                    val serverBox = bounds(root, server)
                    val digits = bounds(root, root.findViewById(R.id.alert_widget_count))
                    val detail = "$language scale=$scale width=$width"
                    assertEquals(detail, "Дача", server.text.toString())
                    assertEquals(detail, android.view.Gravity.CENTER, server.gravity)
                    assertEquals(detail, 0, server.layout.getEllipsisCount(0))
                    assertEquals(detail, root.width / 2f, serverBox.centerX(), 1f)
                    assertEquals("$detail visible Live ink versus caption", serverBox.centerX(), artwork.centerX(), 1f)
                    assertEquals("$detail visible Live ink versus text", visibleText(root, server).centerX(), artwork.centerX(), density + 1f)
                    assertEquals(detail, serverBox.centerX(), icon.centerX(), 1f)
                    assertTrue(detail, artwork.left >= bounds(root, live).left && artwork.right <= bounds(root, live).right)
                    assertEquals(detail, root.height / 2f, icon.centerY(), 1f)
                    assertEquals(detail, icon.centerY(), bell.centerY(), 1f)
                    assertEquals(detail, icon.centerY(), digits.centerY(), 1f)
                    assertEquals(detail, settings.bottom, server.top)
                    assertEquals(detail, settings.right, live.left)
                    assertEquals(detail, live.right, count.left)
                    assertEquals(detail, settings.height, live.height)
                    assertEquals(detail, live.height, count.height)
                }
            }
        }
    }

    @Test fun decorationAndCaptionDoNotStealAnyOfTheThreeTouchTargets() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        instrumentation.runOnMainSync {
            val context = instrumentation.targetContext
            val d = context.resources.displayMetrics.density
            val root = RemoteViews(context.packageName, R.layout.alert_widget_count).apply {
                setTextViewText(R.id.alert_widget_count, "99")
                setViewVisibility(R.id.alert_widget_count_plus, View.VISIBLE)
            }.apply(context, null) as ViewGroup
            root.measure(View.MeasureSpec.makeMeasureSpec((110 * d).roundToInt(), View.MeasureSpec.EXACTLY),
                View.MeasureSpec.makeMeasureSpec((90 * d).roundToInt(), View.MeasureSpec.EXACTLY))
            root.layout(0, 0, root.measuredWidth, root.measuredHeight)
            var hit = View.NO_ID
            for (id in listOf(R.id.alert_widget_settings, R.id.alert_widget_live, R.id.alert_widget_count_area)) {
                root.findViewById<View>(id).setOnTouchListener { _, event ->
                    if (event.actionMasked == MotionEvent.ACTION_DOWN) hit = id
                    true
                }
            }
            val targets = listOf(R.id.alert_widget_bell to R.id.alert_widget_settings,
                R.id.alert_widget_live_icon to R.id.alert_widget_live,
                R.id.alert_widget_count to R.id.alert_widget_count_area,
                R.id.alert_widget_count_plus to R.id.alert_widget_count_area,
                R.id.alert_widget_server to View.NO_ID)
            for ((art, target) in targets) {
                hit = View.NO_ID
                val view = root.findViewById<View>(art)
                val box = bounds(root, view)
                // Include the right-most visible pixels of Live, beside the count.
                val x = if (art == R.id.alert_widget_live_icon) visibleArtwork(root, view as ImageView).right - 1f else box.centerX()
                val now = android.os.SystemClock.uptimeMillis()
                for (action in listOf(MotionEvent.ACTION_DOWN, MotionEvent.ACTION_UP)) {
                    val event = MotionEvent.obtain(now, now, action, x, box.centerY(), 0)
                    try { root.dispatchTouchEvent(event) } finally { event.recycle() }
                }
                assertEquals("touch on ${context.resources.getResourceEntryName(art)}", target, hit)
            }
        }
    }
    @Test fun largeLauncherCellDoesNotStretchTheVisibleWidgetCard() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        instrumentation.runOnMainSync {
            val context = instrumentation.targetContext
            val density = context.resources.displayMetrics.density
            val root = RemoteViews(context.packageName, R.layout.alert_widget_count).apply(context, null)
            val width = (240 * density).toInt()
            val height = (140 * density).toInt()
            root.measure(View.MeasureSpec.makeMeasureSpec(width, View.MeasureSpec.EXACTLY), View.MeasureSpec.makeMeasureSpec(height, View.MeasureSpec.EXACTLY))
            root.layout(0, 0, width, height)
            val card = root.findViewById<View>(R.id.alert_widget_card)
            assertNull(root.background)
            assertNotNull(card.background)
            assertTrue(card.height <= 64 * density)
            assertTrue(kotlin.math.abs(card.top - (height-card.height)/2) <= 1)
            assertEquals(width, card.width)
        }
    }
    @Test fun counterHasAQuietFullNumberAtMinimumWidth() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val capture = InstrumentationRegistry.getArguments().getString("widgetEvidence") == "true"
        instrumentation.runOnMainSync {
            val context = instrumentation.targetContext
            val density = context.resources.displayMetrics.density
            for (number in listOf("0", "17", "99")) {
                val root = RemoteViews(context.packageName, R.layout.alert_widget_count).apply {
                    setTextViewText(R.id.alert_widget_count, number)
                    setTextViewText(R.id.alert_widget_server, "Дача")
                }.apply(context, null)
                root.measure(View.MeasureSpec.makeMeasureSpec((110 * density).toInt(), View.MeasureSpec.EXACTLY),
                    View.MeasureSpec.makeMeasureSpec((90 * density).toInt(), View.MeasureSpec.EXACTLY))
                root.layout(0, 0, root.measuredWidth, root.measuredHeight)
                val count = root.findViewById<TextView>(R.id.alert_widget_count)
                assertEquals(number, count.text.toString())
                assertEquals(android.graphics.Color.parseColor("#475569"), count.currentTextColor)
                assertNull(count.background)
                val left = count.left
                val right = count.right
                assertTrue(count.paint.measureText(number) <= count.width - count.paddingLeft - count.paddingRight)
                val suffix = root.findViewById<TextView>(R.id.alert_widget_count_plus)
                suffix.visibility = View.VISIBLE
                root.measure(View.MeasureSpec.makeMeasureSpec((110 * density).toInt(), View.MeasureSpec.EXACTLY),
                    View.MeasureSpec.makeMeasureSpec((90 * density).toInt(), View.MeasureSpec.EXACTLY))
                root.layout(0, 0, root.measuredWidth, root.measuredHeight)
                assertEquals(left, count.left)
                assertEquals(right, count.right)
                assertEquals("+", suffix.text.toString())
                if (capture && number == "99") {
                    val card = root.findViewById<View>(R.id.alert_widget_card)
                    val preview = Bitmap.createBitmap(card.width, card.height, Bitmap.Config.ARGB_8888)
                    try {
                        card.draw(Canvas(preview))
                        File(context.filesDir, "widget-preview.png").outputStream().use {
                            assertTrue(preview.compress(Bitmap.CompressFormat.PNG, 100, it))
                        }
                    } finally {
                        preview.recycle()
                    }
                }
            }
        }
    }
}
