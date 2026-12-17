/* Den Mail.app's executable: runs `python -m den_mail` inside this process.
 *
 * An embedded interpreter rather than a shell script that execs python, so the
 * process *is* the bundle: the Dock shows Den Mail's name and icon, the
 * UserNotifications framework accepts it, and Launch Services delivers mailto:
 * links to it. The interpreter is the venv in Contents/Resources/venv (made by
 * build-app.sh on top of Homebrew's Python); the package sits next to it.
 */
#include <Python.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int fail(PyConfig *config, PyStatus status) {
    PyConfig_Clear(config);
    if (PyStatus_IsExit(status))
        return status.exitcode;
    Py_ExitStatusException(status);
    return 1;
}

int main(int argc, char **argv) {
    char exe[PATH_MAX], real[PATH_MAX], resources[PATH_MAX], python[PATH_MAX];
    uint32_t size = sizeof exe;
    if (_NSGetExecutablePath(exe, &size) != 0 || realpath(exe, real) == NULL) {
        fprintf(stderr, "den-mail: cannot find the bundle\n");
        return 1;
    }
#ifdef BREW_LIB
    /* GObject introspection names its libraries without a path (libgtk-4.1.dylib), and dyld
       only looks for those in the fallback path, which it reads at start. Info.plist sets it
       for launches from Finder and the Dock; started any other way, set it and start over. */
    if (getenv("DYLD_FALLBACK_LIBRARY_PATH") == NULL) {
        setenv("DYLD_FALLBACK_LIBRARY_PATH", BREW_LIB ":/usr/local/lib:/usr/lib", 1);
        execv(real, argv);
    }
#endif
    char *slash = strrchr(real, '/');             /* .../Contents/MacOS/Den Mail */
    *slash = '\0';
    char contents[PATH_MAX];
    snprintf(contents, sizeof contents, "%s/../Resources", real);
    if (realpath(contents, resources) == NULL) {
        fprintf(stderr, "den-mail: no Resources in the bundle\n");
        return 1;
    }
    snprintf(python, sizeof python, "%s/venv/bin/python3", resources);

    setenv("PYTHONPATH", resources, 1);           /* the den_mail package */
    setenv("DEN_MAIL_BUNDLE", resources, 1);     /* tells the app it runs as Den Mail.app */
    setenv("PYTHONDONTWRITEBYTECODE", "1", 0);    /* keep the bundle's signature intact */
    if (getenv("LANG") == NULL)
        setenv("LANG", "en_US.UTF-8", 1);         /* Finder starts apps without a locale */

    PyConfig config;
    PyConfig_InitPythonConfig(&config);
    PyStatus status = PyConfig_SetBytesString(&config, &config.executable, python);
    if (PyStatus_Exception(status)) return fail(&config, status);
    status = PyConfig_SetBytesArgv(&config, argc, argv);
    if (PyStatus_Exception(status)) return fail(&config, status);
    status = PyConfig_SetString(&config, &config.run_module, L"den_mail");
    if (PyStatus_Exception(status)) return fail(&config, status);
    status = Py_InitializeFromConfig(&config);
    if (PyStatus_Exception(status)) return fail(&config, status);
    PyConfig_Clear(&config);
    return Py_RunMain();
}
