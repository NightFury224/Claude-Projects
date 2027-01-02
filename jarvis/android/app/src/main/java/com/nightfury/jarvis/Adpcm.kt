package com.nightfury.jarvis

/**
 * IMA ADPCM, as the Jarvis pendant sends it: each 20 ms packet is [seq u16][predictor i16][step index u8][flags u8]
 * followed by 160 bytes holding 320 samples, low nibble first. The packet carries the decoder state, so a lost
 * packet costs 20 ms of audio, never the rest of the stream.
 */
object Adpcm {
    private val INDEX = intArrayOf(-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)
    private val STEP = intArrayOf(
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45, 50, 55, 60, 66, 73, 80, 88, 97,
        107, 118, 130, 143, 157, 173, 190, 209, 230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
        876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871,
        5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
        27086, 29794, 32767,
    )
    const val HEADER = 6
    const val SAMPLES = 320

    fun seq(packet: ByteArray): Int = (packet[0].toInt() and 0xFF) or ((packet[1].toInt() and 0xFF) shl 8)

    /** One packet to 16-bit PCM samples. */
    fun decode(packet: ByteArray): ShortArray {
        var predictor = ((packet[2].toInt() and 0xFF) or ((packet[3].toInt() and 0xFF) shl 8)).toShort().toInt()
        var index = (packet[4].toInt() and 0xFF).coerceIn(0, 88)
        val out = ShortArray((packet.size - HEADER) * 2)
        var n = 0
        for (i in HEADER until packet.size) {
            val byte = packet[i].toInt() and 0xFF
            for (code in intArrayOf(byte and 0x0F, byte shr 4)) {
                val step = STEP[index]
                var diff = step shr 3
                if (code and 4 != 0) diff += step
                if (code and 2 != 0) diff += step shr 1
                if (code and 1 != 0) diff += step shr 2
                predictor = if (code and 8 != 0) predictor - diff else predictor + diff
                predictor = predictor.coerceIn(-32768, 32767)
                index = (index + INDEX[code]).coerceIn(0, 88)
                out[n++] = predictor.toShort()
            }
        }
        return out
    }
}
