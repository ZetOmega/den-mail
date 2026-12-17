/* Den Mail Keychain: the one process of Den Mail.app that touches the login Keychain.
 *
 * The legacy (file-based) login Keychain admits a process to an item by two lists: the
 * item's access list, which names apps by their designated requirement, and its partition
 * list, which names them by team ID or, for code without an Apple-issued certificate, by
 * the hash of their code ("cdhash:..."). The app's own hash changes with every rebuild
 * (Den Mail's Python is sealed into the bundle), so each rebuild asked for the login
 * password again. This helper changes only when this file changes: build-app.sh compiles
 * and signs it once and puts the very same signed binary into every build, so one
 * "Always Allow" lasts.
 *
 * It answers only to its parent, and only when that parent is Den Mail signed with the
 * same certificate as the helper itself (build-app.sh's local signing identity), so the
 * items are no more readable by other programs than they were through the app.
 *
 *   Den Mail Keychain get <account>            secret on stdout; exit 1 when there is none
 *   Den Mail Keychain set <account> <label>    secret on stdin
 *   Den Mail Keychain delete <account>
 * Exit 2: a Keychain error (OSStatus on stderr); exit 3: refused (parent not Den Mail).
 */
#include <CommonCrypto/CommonDigest.h>
#include <CoreFoundation/CoreFoundation.h>
#include <Security/Security.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

#define SERVICE "io.github.felsenuboot.DenMail"
#define APP_IDENTIFIER "io.github.felsenuboot.DenMail"
#define MAX_SECRET (64 * 1024)

/* The SHA-1 of the certificate this helper is signed with, as hex; 0 when there is none. */
static int own_leaf_sha1(char hex[41]) {
    SecCodeRef self = NULL;
    SecStaticCodeRef staticSelf = NULL;
    CFDictionaryRef info = NULL;
    int ok = 0;
    if (SecCodeCopySelf(kSecCSDefaultFlags, &self) == errSecSuccess
        && SecCodeCopyStaticCode(self, kSecCSDefaultFlags, &staticSelf) == errSecSuccess
        && SecCodeCopySigningInformation(staticSelf, kSecCSSigningInformation, &info) == errSecSuccess) {
        CFArrayRef certs = CFDictionaryGetValue(info, kSecCodeInfoCertificates);
        if (certs && CFArrayGetCount(certs) > 0) {
            CFDataRef der = SecCertificateCopyData((SecCertificateRef)CFArrayGetValueAtIndex(certs, 0));
            unsigned char digest[CC_SHA1_DIGEST_LENGTH];
            CC_SHA1(CFDataGetBytePtr(der), (CC_LONG)CFDataGetLength(der), digest);
            for (int i = 0; i < CC_SHA1_DIGEST_LENGTH; i++)
                snprintf(hex + 2 * i, 3, "%02x", digest[i]);
            CFRelease(der);
            ok = 1;
        }
    }
    if (info) CFRelease(info);
    if (staticSelf) CFRelease(staticSelf);
    if (self) CFRelease(self);
    return ok;
}

/* Whether the parent process is Den Mail, signed with the helper's own certificate. */
static int parent_is_den_mail(void) {
    char leaf[41];
    if (!own_leaf_sha1(leaf))
        return 0;
    char text[256];
    snprintf(text, sizeof text, "identifier \"%s\" and certificate leaf = H\"%s\"", APP_IDENTIFIER, leaf);
    CFStringRef reqText = CFStringCreateWithCString(NULL, text, kCFStringEncodingUTF8);
    SecRequirementRef req = NULL;
    SecCodeRef parent = NULL;
    pid_t ppid = getppid();
    CFNumberRef pid = CFNumberCreate(NULL, kCFNumberIntType, &ppid);
    const void *keys[] = {kSecGuestAttributePid};
    const void *values[] = {pid};
    CFDictionaryRef attrs = CFDictionaryCreate(NULL, keys, values, 1, &kCFTypeDictionaryKeyCallBacks,
                                               &kCFTypeDictionaryValueCallBacks);
    OSStatus status = SecRequirementCreateWithString(reqText, kSecCSDefaultFlags, &req);
    if (status == errSecSuccess)
        status = SecCodeCopyGuestWithAttributes(NULL, attrs, kSecCSDefaultFlags, &parent);
    if (status == errSecSuccess)
        status = SecCodeCheckValidity(parent, kSecCSDefaultFlags, req);
    if (parent) CFRelease(parent);
    if (req) CFRelease(req);
    CFRelease(attrs);
    CFRelease(pid);
    CFRelease(reqText);
    return status == errSecSuccess;
}

static CFMutableDictionaryRef query(const char *account) {
    CFMutableDictionaryRef q = CFDictionaryCreateMutable(NULL, 0, &kCFTypeDictionaryKeyCallBacks,
                                                         &kCFTypeDictionaryValueCallBacks);
    CFStringRef acct = CFStringCreateWithCString(NULL, account, kCFStringEncodingUTF8);
    CFDictionarySetValue(q, kSecClass, kSecClassGenericPassword);
    CFDictionarySetValue(q, kSecAttrService, CFSTR(SERVICE));
    CFDictionarySetValue(q, kSecAttrAccount, acct);
    CFRelease(acct);
    return q;
}

static int report(const char *what, OSStatus status) {
    if (status == errSecSuccess)
        return 0;
    if (status == errSecItemNotFound)
        return 1;
    fprintf(stderr, "keychain %s failed: OSStatus %d\n", what, (int)status);
    return 2;
}

static int get(const char *account) {
    CFMutableDictionaryRef q = query(account);
    CFDictionarySetValue(q, kSecReturnData, kCFBooleanTrue);
    CFDictionarySetValue(q, kSecMatchLimit, kSecMatchLimitOne);
    CFTypeRef data = NULL;
    OSStatus status = SecItemCopyMatching(q, &data);
    CFRelease(q);
    if (status == errSecSuccess && data) {
        fwrite(CFDataGetBytePtr(data), 1, (size_t)CFDataGetLength(data), stdout);
        CFRelease(data);
    }
    return report("lookup", status);
}

static int set(const char *account, const char *label) {
    static unsigned char secret[MAX_SECRET];
    size_t n = fread(secret, 1, sizeof secret, stdin);
    if (n == sizeof secret) {
        fprintf(stderr, "secret too long\n");
        return 2;
    }
    CFDataRef data = CFDataCreate(NULL, secret, (CFIndex)n);
    memset(secret, 0, sizeof secret);
    CFStringRef lbl = CFStringCreateWithCString(NULL, label, kCFStringEncodingUTF8);
    CFMutableDictionaryRef q = query(account);
    CFMutableDictionaryRef change = CFDictionaryCreateMutable(NULL, 0, &kCFTypeDictionaryKeyCallBacks,
                                                              &kCFTypeDictionaryValueCallBacks);
    CFDictionarySetValue(change, kSecValueData, data);
    CFDictionarySetValue(change, kSecAttrLabel, lbl);
    OSStatus status = SecItemUpdate(q, change);
    if (status == errSecItemNotFound) {
        CFDictionarySetValue(q, kSecValueData, data);
        CFDictionarySetValue(q, kSecAttrLabel, lbl);
        status = SecItemAdd(q, NULL);
    }
    CFRelease(change);
    CFRelease(q);
    CFRelease(lbl);
    CFRelease(data);
    return report("store", status);
}

static int delete(const char *account) {
    CFMutableDictionaryRef q = query(account);
    OSStatus status = SecItemDelete(q);
    CFRelease(q);
    return status == errSecItemNotFound ? 0 : report("delete", status);
}

int main(int argc, char **argv) {
    if (!parent_is_den_mail()) {
        fprintf(stderr, "Den Mail Keychain answers only to Den Mail\n");
        return 3;
    }
    if (argc == 3 && strcmp(argv[1], "get") == 0)
        return get(argv[2]);
    if (argc == 4 && strcmp(argv[1], "set") == 0)
        return set(argv[2], argv[3]);
    if (argc == 3 && strcmp(argv[1], "delete") == 0)
        return delete(argv[2]);
    fprintf(stderr, "usage: Den Mail Keychain get|delete <account> | set <account> <label>\n");
    return 2;
}
