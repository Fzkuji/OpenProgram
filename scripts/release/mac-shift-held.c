/* Read Shift in the signed shell before Electron is ready. No child process
   needs to start or exit, even when opening the recovery window. */
#define NAPI_VERSION 8
#include <node_api.h>
#include <CoreGraphics/CoreGraphics.h>

static napi_value shift_held(napi_env env, napi_callback_info info) {
    (void)info;
    CGEventFlags flags = CGEventSourceFlagsState(kCGEventSourceStateCombinedSessionState);
    napi_value held;
    if (napi_get_boolean(env, (flags & kCGEventFlagMaskShift) != 0, &held) != napi_ok) return NULL;
    return held;
}

NAPI_MODULE_INIT() {
    (void)exports;
    napi_value read;
    if (napi_create_function(env, "shiftHeld", NAPI_AUTO_LENGTH, shift_held, NULL, &read) != napi_ok) return NULL;
    return read;
}
