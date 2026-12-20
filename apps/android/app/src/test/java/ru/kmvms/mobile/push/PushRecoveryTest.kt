package ru.kmvms.mobile.push

import org.junit.Assert.assertEquals
import org.junit.Test

class PushRecoveryTest {
    @Test fun onlyConfirmedRevisionEndsWidgetRetries() {
        val route = PushBinding("nas","device",false,"key",7,null,PushStatus.OFF,badgeEnabled=true)
        assertEquals(true,route.uploadPending)
        assertEquals(false,route.copy(confirmedRevision=7).uploadPending)
        assertEquals(true,route.copy(confirmedRevision=7,revision=8,badgeEnabled=false).uploadPending)
    }
    @Test fun failedUnsubscribeStillLogsOut() = kotlinx.coroutines.runBlocking {
        var loggedOut = false
        assertEquals(false, ru.kmvms.mobile.revokeRemovedProfile({ error("offline") }, { loggedOut = true }))
        assertEquals(true, loggedOut)
        assertEquals(true, ru.kmvms.mobile.revokeRemovedProfile({}, {}))
        assertEquals(false, ru.kmvms.mobile.revokeRemovedProfile({}, { error("offline") }))
    }

    @Test fun discardedRouteCanBeReuploadedButExpiredRouteNeedsTheService() {
        assertEquals(PushRecovery.REUPLOAD, PushRecovery.forServer(4, 4, false, false, "push_endpoint_invalid"))
        assertEquals(PushRecovery.NEEDS_SERVICE, PushRecovery.forServer(4, 4, false, false, "push_registration_expired"))
    }

    @Test fun staleOrDeliberatelyDisabledRegistrationIsNotRestored() {
        assertEquals(PushRecovery.NONE, PushRecovery.forServer(4, 5, false, false, "push_endpoint_invalid"))
        assertEquals(PushRecovery.NONE, PushRecovery.forServer(4, 4, false, false, "disabled"))
        assertEquals(PushRecovery.NONE, PushRecovery.forServer(4, 4, false, true, "push_endpoint_invalid"))
        assertEquals(PushRecovery.NONE, PushRecovery.forServer(4, 4, true, false, "push_endpoint_invalid"))
    }
}
