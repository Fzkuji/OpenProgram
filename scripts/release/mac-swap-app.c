/* Exchange two bundles on one volume. A failed exchange leaves both in place. */
#include <stdio.h>

int main(int argc, char **argv) {
    if (argc != 3) return 2;
    return renamex_np(argv[1], argv[2], RENAME_SWAP) == 0 ? 0 : 1;
}
