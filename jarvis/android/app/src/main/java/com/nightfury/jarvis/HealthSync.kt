package com.nightfury.jarvis

import android.content.Context
import android.content.pm.PackageManager
import android.health.connect.AggregateRecordsRequest
import android.health.connect.AggregateRecordsResponse
import android.health.connect.HealthConnectException
import android.health.connect.HealthConnectManager
import android.health.connect.ReadRecordsRequestUsingFilters
import android.health.connect.ReadRecordsResponse
import android.health.connect.TimeInstantRangeFilter
import android.health.connect.datatypes.AggregationType
import android.health.connect.datatypes.ExerciseSessionRecord
import android.health.connect.datatypes.HeartRateRecord
import android.health.connect.datatypes.Record
import android.health.connect.datatypes.RestingHeartRateRecord
import android.health.connect.datatypes.SleepSessionRecord
import android.health.connect.datatypes.StepsRecord
import android.os.Build
import android.os.OutcomeReceiver
import android.annotation.TargetApi
import org.json.JSONArray
import org.json.JSONObject
import java.time.Duration
import java.time.LocalDate
import java.time.ZoneId
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * Sleep, steps, heart rate and exercise for the last few days, from Health Connect (your Galaxy Watch
 * data reaches it through Samsung Health). Uses Android's own Health Connect API, so it needs
 * Android 14 or newer and no libraries. Sent to the Pi at most every 6 hours.
 */
object HealthSync {
    val PERMISSIONS = arrayOf(
        "android.permission.health.READ_STEPS",
        "android.permission.health.READ_SLEEP",
        "android.permission.health.READ_HEART_RATE",
        "android.permission.health.READ_RESTING_HEART_RATE",
        "android.permission.health.READ_EXERCISE",
    )
    private const val EVERY_MS = 6 * 60 * 60 * 1000L

    fun supported() = Build.VERSION.SDK_INT >= 34

    fun granted(context: Context) =
        supported() && PERMISSIONS.all { context.checkSelfPermission(it) == PackageManager.PERMISSION_GRANTED }

    /** Called from the upload loop; does nothing unless it is on, allowed and due. */
    fun maybeRun(context: Context, force: Boolean = false): String? {
        val settings = Settings(context)
        if (!settings.healthSync || !granted(context)) return null
        if (!force && System.currentTimeMillis() - settings.lastHealthSyncMs < EVERY_MS) return null
        @Suppress("NewApi")
        val payload = collect(context, 3)
        val reply = PiApi.postBytes(settings, "/health", payload.toString().toByteArray(), "application/json")
        if (reply.ok) settings.lastHealthSyncMs = System.currentTimeMillis()
        return if (reply.ok) "health: ${reply.json?.optInt("days")} days" else reply.error
    }

    @TargetApi(34)
    fun collect(context: Context, days: Int): JSONObject {
        val hcm = context.getSystemService(HealthConnectManager::class.java)
        val zone = ZoneId.systemDefault()
        val out = JSONArray()
        for (i in days - 1 downTo 0) {
            val date = LocalDate.now(zone).minusDays(i.toLong())
            val start = date.atStartOfDay(zone).toInstant()
            val end = date.plusDays(1).atStartOfDay(zone).toInstant()
            val dayFilter = TimeInstantRangeFilter.Builder().setStartTime(start).setEndTime(end).build()
            val day = JSONObject().put("day", date.toString())
            aggregate(hcm, dayFilter, StepsRecord.STEPS_COUNT_TOTAL)?.let { day.put("steps", it) }
            val hr = JSONObject()
            aggregate(hcm, dayFilter, HeartRateRecord.BPM_AVG)?.let { hr.put("avg", it) }
            aggregate(hcm, dayFilter, HeartRateRecord.BPM_MIN)?.let { hr.put("min", it) }
            aggregate(hcm, dayFilter, HeartRateRecord.BPM_MAX)?.let { hr.put("max", it) }
            aggregate(hcm, dayFilter, RestingHeartRateRecord.BPM_AVG)?.let { hr.put("resting", it) }
            if (hr.length() > 0) day.put("heart_rate", hr)
            // The night that ends on this day: sleep starting between 18:00 the evening before and 18:00.
            val nightFilter = TimeInstantRangeFilter.Builder()
                .setStartTime(start.minus(Duration.ofHours(6))).setEndTime(end.minus(Duration.ofHours(6))).build()
            val sleep = JSONArray()
            for (s in read(hcm, SleepSessionRecord::class.java, nightFilter)) {
                sleep.put(JSONObject().put("start", s.startTime.toEpochMilli()).put("end", s.endTime.toEpochMilli()))
            }
            if (sleep.length() > 0) day.put("sleep", sleep)
            val exercise = read(hcm, ExerciseSessionRecord::class.java, dayFilter)
                .sumOf { Duration.between(it.startTime, it.endTime).toMinutes() }
            if (exercise > 0) day.put("exercise_min", exercise)
            out.put(day)
        }
        return JSONObject().put("days", out)
    }

    @TargetApi(34)
    private fun <T : Any> aggregate(hcm: HealthConnectManager, filter: TimeInstantRangeFilter, type: AggregationType<T>): T? {
        val latch = CountDownLatch(1)
        var result: T? = null
        val request = AggregateRecordsRequest.Builder<T>(filter).addAggregationType(type).build()
        hcm.aggregate(request, Executors.newSingleThreadExecutor(),
            object : OutcomeReceiver<AggregateRecordsResponse<T>, HealthConnectException> {
                override fun onResult(response: AggregateRecordsResponse<T>) {
                    result = response.get(type)
                    latch.countDown()
                }
                override fun onError(error: HealthConnectException) {
                    latch.countDown()
                }
            })
        latch.await(20, TimeUnit.SECONDS)
        return result
    }

    @TargetApi(34)
    private fun <T : Record> read(hcm: HealthConnectManager, type: Class<T>, filter: TimeInstantRangeFilter): List<T> {
        val latch = CountDownLatch(1)
        var result: List<T> = emptyList()
        val request = ReadRecordsRequestUsingFilters.Builder(type).setTimeRangeFilter(filter).setPageSize(500).build()
        hcm.readRecords(request, Executors.newSingleThreadExecutor(),
            object : OutcomeReceiver<ReadRecordsResponse<T>, HealthConnectException> {
                override fun onResult(response: ReadRecordsResponse<T>) {
                    result = response.records
                    latch.countDown()
                }
                override fun onError(error: HealthConnectException) {
                    latch.countDown()
                }
            })
        latch.await(20, TimeUnit.SECONDS)
        return result
    }
}
