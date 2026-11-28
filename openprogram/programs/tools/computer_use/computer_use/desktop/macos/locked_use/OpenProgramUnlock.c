/*
 * OpenProgramUnlock: the authorization plug-in that lets OpenProgram unlock a
 * locked Mac for a running computer_use turn (locked_use/__init__.py).
 *
 * Installed in /Library/Security/SecurityAgentPlugins, its one mechanism,
 * OpenProgramUnlock:allow, is the first choice of the screensaver unlock
 * rule (system.login.screensaver, one of: this, then the password). Each
 * unlock attempt asks the worker over a Unix socket whether this attempt is
 * one it started. The answer counts only from a process signed by
 * OpenProgram's Developer ID team as the runtime; anything else (no socket,
 * another signer, a timeout, any other answer) denies, and macOS asks for
 * the password as it always does.
 */
#include <CoreFoundation/CoreFoundation.h>
#include <Security/AuthorizationPlugin.h>
#include <Security/Security.h>
#include <bsm/libbsm.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

#define SOCKET_PATH "/tmp/ai.openprogram.unlock/unlock.sock"
#define PEER_REQUIREMENT \
    "identifier \"ai.openprogram.runtime\" and anchor apple generic " \
    "and certificate leaf[subject.OU] = \"P7U5M4PX5L\""
#define QUESTION "unlock\n"
#define ALLOW "allow\n"

typedef struct {
    const AuthorizationCallbacks *callbacks;
} Plugin;

typedef struct {
    Plugin *plugin;
    AuthorizationEngineRef engine;
} Mechanism;

/* Whether the process at the other end of the socket is OpenProgram's signed runtime. */
static int peer_is_openprogram(int fd) {
    audit_token_t token;
    socklen_t size = sizeof(token);
    if (getsockopt(fd, SOL_LOCAL, LOCAL_PEERTOKEN, &token, &size) != 0 || size != sizeof(token)) {
        return 0;
    }
    CFDataRef data = CFDataCreate(NULL, (const UInt8 *)&token, sizeof(token));
    if (data == NULL) {
        return 0;
    }
    const void *keys[] = {kSecGuestAttributeAudit};
    const void *values[] = {data};
    CFDictionaryRef attributes = CFDictionaryCreate(NULL, keys, values, 1, &kCFTypeDictionaryKeyCallBacks,
                                                    &kCFTypeDictionaryValueCallBacks);
    CFRelease(data);
    if (attributes == NULL) {
        return 0;
    }
    SecCodeRef code = NULL;
    OSStatus status = SecCodeCopyGuestWithAttributes(NULL, attributes, kSecCSDefaultFlags, &code);
    CFRelease(attributes);
    if (status != errSecSuccess || code == NULL) {
        return 0;
    }
    SecRequirementRef requirement = NULL;
    status = SecRequirementCreateWithString(CFSTR(PEER_REQUIREMENT), kSecCSDefaultFlags, &requirement);
    if (status == errSecSuccess && requirement != NULL) {
        status = SecCodeCheckValidity(code, kSecCSDefaultFlags, requirement);
        CFRelease(requirement);
    } else {
        status = errSecCSReqInvalid;
    }
    CFRelease(code);
    return status == errSecSuccess;
}

/* Whether the worker started this unlock attempt; every failure is a no. */
static int worker_allows(void) {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        return 0;
    }
    struct timeval timeout = {1, 500000};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
    int on = 1;
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof(on));
    struct sockaddr_un address;
    memset(&address, 0, sizeof(address));
    address.sun_family = AF_UNIX;
    strlcpy(address.sun_path, SOCKET_PATH, sizeof(address.sun_path));
    int allowed = 0;
    if (connect(fd, (struct sockaddr *)&address, sizeof(address)) == 0 && peer_is_openprogram(fd)
        && write(fd, QUESTION, strlen(QUESTION)) == (ssize_t)strlen(QUESTION)) {
        char answer[16];
        size_t length = 0;
        while (length < sizeof(answer) - 1) {
            ssize_t got = read(fd, answer + length, sizeof(answer) - 1 - length);
            if (got <= 0) {
                break;
            }
            length += (size_t)got;
            if (memchr(answer, '\n', length) != NULL) {
                break;
            }
        }
        answer[length] = '\0';
        allowed = strcmp(answer, ALLOW) == 0;
    }
    close(fd);
    return allowed;
}

static OSStatus PluginDestroy(AuthorizationPluginRef plugin) {
    free(plugin);
    return errAuthorizationSuccess;
}

static OSStatus MechanismCreate(AuthorizationPluginRef plugin, AuthorizationEngineRef engine,
                                AuthorizationMechanismId mechanismId, AuthorizationMechanismRef *outMechanism) {
    (void)mechanismId;
    Mechanism *mechanism = calloc(1, sizeof(Mechanism));
    if (mechanism == NULL) {
        return errAuthorizationInternal;
    }
    mechanism->plugin = (Plugin *)plugin;
    mechanism->engine = engine;
    *outMechanism = mechanism;
    return errAuthorizationSuccess;
}

static OSStatus MechanismInvoke(AuthorizationMechanismRef inMechanism) {
    Mechanism *mechanism = (Mechanism *)inMechanism;
    AuthorizationResult result = worker_allows() ? kAuthorizationResultAllow : kAuthorizationResultDeny;
    return mechanism->plugin->callbacks->SetResult(mechanism->engine, result);
}

static OSStatus MechanismDeactivate(AuthorizationMechanismRef inMechanism) {
    Mechanism *mechanism = (Mechanism *)inMechanism;
    return mechanism->plugin->callbacks->DidDeactivate(mechanism->engine);
}

static OSStatus MechanismDestroy(AuthorizationMechanismRef mechanism) {
    free(mechanism);
    return errAuthorizationSuccess;
}

static const AuthorizationPluginInterface interface = {
    kAuthorizationPluginInterfaceVersion,
    PluginDestroy,
    MechanismCreate,
    MechanismInvoke,
    MechanismDeactivate,
    MechanismDestroy,
};

extern OSStatus AuthorizationPluginCreate(const AuthorizationCallbacks *callbacks, AuthorizationPluginRef *outPlugin,
                                          const AuthorizationPluginInterface **outPluginInterface) {
    Plugin *plugin = calloc(1, sizeof(Plugin));
    if (plugin == NULL) {
        return errAuthorizationInternal;
    }
    plugin->callbacks = callbacks;
    *outPlugin = plugin;
    *outPluginInterface = &interface;
    return errAuthorizationSuccess;
}
