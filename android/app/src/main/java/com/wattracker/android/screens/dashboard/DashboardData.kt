package com.wattracker.android.screens.dashboard

import com.wattracker.android.R
import com.wattracker.android.cloud.ActivitySummary
import com.wattracker.android.cloud.CloudPayload
import com.wattracker.android.cloud.CloudSnapshot
import com.wattracker.android.cloud.LoadPoint
import com.wattracker.android.cloud.PowerCurve
import com.wattracker.android.cloud.RiderProfile
import com.wattracker.android.cloud.TrainingState
import com.wattracker.android.screens.PublishedTime
import java.time.Instant
import java.util.Calendar
import java.util.Date
import java.util.Locale
import java.util.TimeZone

/**
 * Window selection for the training load history chart.
 */
enum class LoadWindow(val labelRes: Int, val days: Int) {
    SIX_WEEKS(R.string.window_6_weeks, 42),
    SIX_MONTHS(R.string.window_6_months, 183),
    ONE_YEAR(R.string.window_1_year, 365),
}

/**
 * The load chart's single y axis: every plotted value, TSS bars included.
 *
 * The bars share the lines' axis rather than getting a scale of their own, so
 * a 250-TSS day sets the top of the chart instead of being drawn past it.
 * Zero is always in range because the bars grow from it. Null when nothing in
 * [points] can be plotted.
 */
fun loadAxisRange(points: List<LoadPoint>): ClosedFloatingPointRange<Double>? {
    val values = points.flatMap { listOfNotNull(it.ctl, it.atl, it.tsb, it.tss) }.filter { it.isFinite() }
    if (values.isEmpty()) return null
    val min = minOf(values.min(), 0.0)
    var max = maxOf(values.max(), 0.0)
    if (max <= min) max = min + 10.0
    return min..max
}

/**
 * The subset of a dashboard snapshot the screen needs to render.
 */
data class DashboardData(
    val profile: RiderProfile?,
    val training: TrainingState?,
    val curve: PowerCurve?,
    val loadPoints: List<LoadPoint>,
    val activities: List<ActivitySummary>,
    val source: CloudSnapshot.Source,
    val asOf: Long,
) {
    private var preParsedDates: List<Date?>? = null

    private val parsedLoadDates: List<Date?> by lazy {
        preParsedDates ?: loadPoints.map { parseDate(it.date) }
    }

    companion object {
        /**
         * The recent-rides order. Stores hand activities back sorted by object
         * id as text, which is not date order, so every list is sorted here.
         */
        val newestFirst: Comparator<ActivitySummary> = Comparator { lhs, rhs ->
            (rhs.startTime ?: "").compareTo(lhs.startTime ?: "")
        }

        /** The live `activity` summaries in [snapshot], newest first. */
        fun activitiesFrom(snapshot: CloudSnapshot): List<ActivitySummary> =
            snapshot.items
                .filter { !it.deleted }
                .mapNotNull { (it.payload as? CloudPayload.Activity)?.value }
                .sortedWith(newestFirst)

        fun fromSnapshot(snapshot: CloudSnapshot): DashboardData =
            fromSnapshot(snapshot, ::parseDate)

        internal fun fromSnapshot(
            snapshot: CloudSnapshot,
            dateParser: (String?) -> Date?,
        ): DashboardData {
            var profile: RiderProfile? = null
            var training: TrainingState? = null
            var curve: PowerCurve? = null
            val points = mutableListOf<LoadPoint>()
            val activities = mutableListOf<ActivitySummary>()

            for (item in snapshot.items) {
                if (item.deleted) continue
                when (val payload = item.payload) {
                    is CloudPayload.Profile -> profile = payload.value
                    is CloudPayload.TrainingState -> training = payload.value
                    is CloudPayload.LoadPoint -> points.add(payload.value)
                    is CloudPayload.Curve -> curve = payload.value
                    is CloudPayload.Activity -> activities.add(payload.value)
                    else -> {}
                }
            }

            // Pre-parse each point once before sorting and retain the parsed dates
            // for `latestLoadPoint` and `points(window)` (#589 H25).
            val keyed = points.map { it to dateParser(it.date) }
            val sortedKeyed = keyed.sortedWith { lhs, rhs ->
                val leftDate = lhs.second
                val rightDate = rhs.second
                when {
                    leftDate != null && rightDate != null -> leftDate.compareTo(rightDate)
                    leftDate != null -> -1
                    rightDate != null -> 1
                    else -> (lhs.first.date ?: "").compareTo(rhs.first.date ?: "")
                }
            }

            val sortedPoints = sortedKeyed.map { it.first }
            val sortedDates = sortedKeyed.map { it.second }
            val sortedActivities = activities.sortedWith(newestFirst)

            return DashboardData(
                profile = profile,
                training = training,
                curve = curve,
                loadPoints = sortedPoints,
                activities = sortedActivities,
                source = snapshot.source,
                asOf = snapshot.asOf,
            ).apply {
                preParsedDates = sortedDates
            }
        }

        /**
         * A published date or timestamp as an instant, or null when this
         * client will not read it.
         *
         * 10-character date-only values (`YYYY-MM-DD`) go straight to
         * [PublishedTime.parseDay] so they never throw and catch timestamp
         * parse exceptions on the hot path (#589 H25).
         */
        fun parseDate(value: String?): Date? =
            parseDateWith(value, PublishedTime::parse, PublishedTime::parseDay)

        internal fun parseDateWith(
            value: String?,
            parseTimestamp: (String?) -> Instant?,
            parseDay: (String?) -> Instant?,
        ): Date? {
            if (value.isNullOrBlank()) return null
            val instant = if (value.length == 10) {
                parseDay(value)
            } else {
                parseTimestamp(value) ?: parseDay(value)
            }
            return instant?.let(Date::from)
        }

        fun formatNumber(value: Double?, suffix: String = ""): String {
            if (value == null || !value.isFinite()) return "—"
            val formatted = String.format(Locale.US, "%.1f", value)
            val trimmed = if (formatted.endsWith(".0")) {
                formatted.dropLast(2)
            } else {
                formatted
            }
            return trimmed + suffix
        }
    }

    /** The rider's current FTP if available from training state or profile. */
    val currentFTP: Double?
        get() = training?.ftp ?: profile?.resolvedFTP

    /** The rider's Critical Power if available from training state or curve. */
    val currentCP: Double?
        get() = training?.cp ?: curve?.cp

    /** The rider's W' if available from training state or curve. */
    val currentWPrime: Double?
        get() = training?.wprime ?: curve?.wprime

    /** Weight in kg if published. */
    val weightKg: Double?
        get() = profile?.weightKg

    /** The newest usable load record. */
    val latestLoadPoint: LoadPoint?
        get() {
            val dates = parsedLoadDates
            var bestPoint: LoadPoint? = null
            var bestTime = Long.MIN_VALUE
            for (i in loadPoints.indices) {
                val point = loadPoints[i]
                val date = dates[i] ?: continue
                if (point.ctl == null && point.atl == null && point.tsb == null) continue
                if (bestPoint == null || date.time > bestTime) {
                    bestPoint = point
                    bestTime = date.time
                }
            }
            return bestPoint
        }

    val currentCTL: Double?
        get() = training?.ctl ?: latestLoadPoint?.ctl

    val currentATL: Double?
        get() = training?.atl ?: latestLoadPoint?.atl

    val currentTSB: Double?
        get() = training?.tsb ?: latestLoadPoint?.tsb

    /**
     * Whether the snapshot has any usable data.
     */
    val hasAnyData: Boolean
        get() {
            if (loadPoints.any { it.tss != null || it.ctl != null || it.atl != null || it.tsb != null }) {
                return true
            }
            if (profile?.resolvedFTP != null || profile?.weightKg != null || profile?.power?.available == true || profile?.heartRate?.available == true) {
                return true
            }
            if (training?.ftp != null || training?.cp != null || training?.wprime != null || training?.decoupling != null) {
                return true
            }
            val c = curve ?: return false
            return !c.measured.isNullOrEmpty() || !c.allTime.isNullOrEmpty() || !c.lastRide.isNullOrEmpty() || !c.model.isNullOrEmpty() || c.cp != null || c.wprime != null
        }

    /**
     * Filters load points for the selected window relative to the newest point's date in snapshot.
     */
    fun points(window: LoadWindow): List<LoadPoint> {
        val dates = parsedLoadDates
        var latestDate: Date? = null
        for (date in dates) {
            if (date != null && (latestDate == null || date > latestDate)) {
                latestDate = date
            }
        }
        val newest = latestDate ?: return emptyList()
        val cal = Calendar.getInstance(TimeZone.getTimeZone("UTC")).apply {
            time = newest
            add(Calendar.DAY_OF_YEAR, -window.days)
        }
        val cutoff = cal.time
        val result = ArrayList<LoadPoint>(loadPoints.size)
        for (i in loadPoints.indices) {
            val date = dates[i] ?: continue
            if (date >= cutoff && date <= newest) {
                result.add(loadPoints[i])
            }
        }
        return result
    }
}
