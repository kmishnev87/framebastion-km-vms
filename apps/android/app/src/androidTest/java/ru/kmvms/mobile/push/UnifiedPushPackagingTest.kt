package ru.kmvms.mobile.push

import android.content.ComponentName
import androidx.test.platform.app.InstrumentationRegistry
import java.security.MessageDigest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test

class UnifiedPushPackagingTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val app = instrumentation.targetContext
    private val namespace = "org.unifiedpush.android.embedded_fcm_distributor"

    @Test fun matchingLicenceAndSourceAreReadableInsideTheInstalledApk() {
        fun asset(name: String) = app.assets.open("third-party/unifiedpush/$name").use { it.readBytes() }
        fun digest(name: String) = MessageDigest.getInstance("SHA-256").digest(asset(name)).joinToString("") {
            "%02x".format(it.toInt() and 0xff)
        }
        val notice = asset("NOTICE.txt").decodeToString()
        assertTrue("Embedded FCM Distributor 3.1.0" in notice)
        assertTrue("UnifiedPush Android connector 3.3.5" in notice)
        assertTrue("Version 2.1, February 1999" in asset("LGPL-2.1.txt").decodeToString())
        assertTrue("Version 2.0, January 2004" in asset("APACHE-2.0-connector.txt").decodeToString())
        assertEquals("57db25d6e1b06ea5e373209e3bb44b65cd5909f4fc863a45398577a8e34ff3a4",
            digest("embedded-fcm-distributor-3.1.0-source.tgz"))
    }

    @Test fun fallbackReceiverKeepsItsExistingAndroidPermissionBoundary() {
        @Suppress("DEPRECATION")
        val gms = app.packageManager.getReceiverInfo(ComponentName(app.packageName, "$namespace.impl.FirebaseReceiver"), 0)
        @Suppress("DEPRECATION")
        val embedded = app.packageManager.getReceiverInfo(ComponentName(app.packageName, "$namespace.impl.UnifiedPushReceiver"), 0)
        assertTrue(gms.enabled && gms.exported)
        assertEquals("com.google.android.c2dm.permission.SEND", gms.permission)
        assertTrue(embedded.enabled)
        assertFalse(embedded.exported)
    }

    @Test fun installedReceiverCanComeFromAnIndependentlyModifiedTree() {
        val expected = InstrumentationRegistry.getArguments().getString("kmvmsRelinkProof")
        assumeTrue("Only exercised for the source-override APK", !expected.isNullOrEmpty())
        val receiver = app.classLoader.loadClass("$namespace.impl.FirebaseReceiver")
        assertEquals(expected, receiver.getMethod("kmvmsRelinkProof").invoke(receiver.getDeclaredConstructor().newInstance()))
    }
}
