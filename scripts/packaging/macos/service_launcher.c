/*
 * Launch the bundled Python runtime from inside Millionaire.app.
 *
 * macOS attributes Local Network privacy to the bundle that owns the
 * connecting process. Running the bare runtime interpreter gives the process
 * no bundle identity, so launchd jobs are silently denied local network
 * access. This launcher stays in the executable's own process (it never
 * execs), which keeps the bundle identity for privacy checks.
 */

#include <dlfcn.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef int (*Py_BytesMainFn)(int, char **);

int main(int argc, char **argv) {
    char exe[PATH_MAX];
    uint32_t size = sizeof(exe);
    if (_NSGetExecutablePath(exe, &size) != 0) {
        fprintf(stderr, "MillionaireService: executable path too long\n");
        return 127;
    }
    char resolved[PATH_MAX];
    if (realpath(exe, resolved) == NULL) {
        fprintf(stderr, "MillionaireService: cannot resolve executable path\n");
        return 127;
    }

    /* .../MillionaireService.app/Contents/MacOS/MillionaireService -> install root */
    char root[PATH_MAX];
    snprintf(root, sizeof(root), "%s", resolved);
    for (int i = 0; i < 4; i++) {
        char *slash = strrchr(root, '/');
        if (slash == NULL) {
            fprintf(stderr, "MillionaireService: invalid bundle layout\n");
            return 127;
        }
        *slash = '\0';
    }
    char runtime[PATH_MAX];
    snprintf(runtime, sizeof(runtime), "%s/runtime", root);
    char library[PATH_MAX];
    snprintf(library, sizeof(library), "%s/lib/libpython3.13.dylib", runtime);
    if (access(library, R_OK) != 0) {
        fprintf(stderr, "MillionaireService: missing runtime at %s\n", runtime);
        return 127;
    }

    setenv("PYTHONHOME", runtime, 1);
    void *handle = dlopen(library, RTLD_NOW | RTLD_GLOBAL);
    if (handle == NULL) {
        fprintf(stderr, "MillionaireService: %s\n", dlerror());
        return 127;
    }
    Py_BytesMainFn py_main = (Py_BytesMainFn)dlsym(handle, "Py_BytesMain");
    if (py_main == NULL) {
        fprintf(stderr, "MillionaireService: Py_BytesMain not found\n");
        return 127;
    }

    if (argc <= 1) {
        char *fallback[] = {argv[0], "-m", "quantide.cli", NULL};
        return py_main(3, fallback);
    }
    return py_main(argc, argv);
}
