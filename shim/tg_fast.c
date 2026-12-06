#if defined(__APPLE__)
#define _DARWIN_C_SOURCE
#else
#define _POSIX_C_SOURCE 200809L
#endif

#include <ctype.h>
#include <errno.h>
#include <limits.h>
#include <math.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

extern char **environ;

typedef struct {
    char *data;
    size_t len;
    size_t cap;
} Buf;

static bool buf_reserve(Buf *b, size_t extra) {
    if (extra > SIZE_MAX - b->len - 1) return false;
    size_t need = b->len + extra + 1;
    if (need <= b->cap) return true;
    size_t cap = b->cap ? b->cap : 256;
    while (cap < need) {
        if (cap > SIZE_MAX / 2) {
            cap = need;
            break;
        }
        cap *= 2;
    }
    char *next = realloc(b->data, cap);
    if (!next) return false;
    b->data = next;
    b->cap = cap;
    return true;
}

static bool buf_append_bytes(Buf *b, const char *s, size_t n) {
    if (!buf_reserve(b, n)) return false;
    if (n > 0) memcpy(b->data + b->len, s, n);
    b->len += n;
    b->data[b->len] = '\0';
    return true;
}

static bool buf_append_str(Buf *b, const char *s) {
    return buf_append_bytes(b, s, strlen(s));
}

static bool buf_append_char(Buf *b, char c) {
    return buf_append_bytes(b, &c, 1);
}

static bool buf_append_json_str(Buf *b, const char *s, size_t n) {
    if (!buf_append_char(b, '"')) return false;
    for (size_t i = 0; i < n; i++) {
        unsigned char c = (unsigned char)s[i];
        switch (c) {
            case '"':
                if (!buf_append_bytes(b, "\\\"", 2)) return false;
                break;
            case '\\':
                if (!buf_append_bytes(b, "\\\\", 2)) return false;
                break;
            case '\b':
                if (!buf_append_bytes(b, "\\b", 2)) return false;
                break;
            case '\f':
                if (!buf_append_bytes(b, "\\f", 2)) return false;
                break;
            case '\n':
                if (!buf_append_bytes(b, "\\n", 2)) return false;
                break;
            case '\r':
                if (!buf_append_bytes(b, "\\r", 2)) return false;
                break;
            case '\t':
                if (!buf_append_bytes(b, "\\t", 2)) return false;
                break;
            default:
                if (c < 0x20) {
                    char esc[7];
                    snprintf(esc, sizeof(esc), "\\u%04x", c);
                    if (!buf_append_bytes(b, esc, 6)) return false;
                } else {
                    if (!buf_append_char(b, (char)c)) return false;
                }
                break;
        }
    }
    return buf_append_char(b, '"');
}

static bool buf_append_utf8(Buf *b, uint32_t cp) {
    char out[4];
    size_t n = 0;
    if (cp <= 0x7F) {
        out[0] = (char)cp;
        n = 1;
    } else if (cp <= 0x7FF) {
        out[0] = (char)(0xC0 | (cp >> 6));
        out[1] = (char)(0x80 | (cp & 0x3F));
        n = 2;
    } else if (cp <= 0xFFFF) {
        out[0] = (char)(0xE0 | (cp >> 12));
        out[1] = (char)(0x80 | ((cp >> 6) & 0x3F));
        out[2] = (char)(0x80 | (cp & 0x3F));
        n = 3;
    } else if (cp <= 0x10FFFF) {
        out[0] = (char)(0xF0 | (cp >> 18));
        out[1] = (char)(0x80 | ((cp >> 12) & 0x3F));
        out[2] = (char)(0x80 | ((cp >> 6) & 0x3F));
        out[3] = (char)(0x80 | (cp & 0x3F));
        n = 4;
    } else {
        return false;
    }
    return buf_append_bytes(b, out, n);
}

static void copy_str(char *dst, size_t dst_cap, const char *src) {
    if (dst_cap == 0) return;
    size_t n = strlen(src);
    if (n >= dst_cap) n = dst_cap - 1;
    memcpy(dst, src, n);
    dst[n] = '\0';
}

static void lowercase_copy(char *dst, size_t dst_cap, const char *src) {
    size_t i = 0;
    for (; src[i] != '\0' && i + 1 < dst_cap; i++) {
        dst[i] = (char)tolower((unsigned char)src[i]);
    }
    dst[i] = '\0';
}

static bool valid_role(const char *role) {
    if (!role || !role[0]) return false;
    size_t n = 0;
    for (const char *p = role; *p; p++, n++) {
        unsigned char c = (unsigned char)*p;
        if (!(isalnum(c) || c == '_' || c == '-')) return false;
    }
    return n <= 64;
}

typedef struct {
    const char *account;
    const char *role;
    double wait_sec;
    bool ok;
} Target;

static bool is_kept_single(const char *cmd) {
    return strcmp(cmd, "dialogs") == 0 || strcmp(cmd, "read") == 0 ||
           strcmp(cmd, "search") == 0 || strcmp(cmd, "message") == 0 ||
           strcmp(cmd, "info") == 0 || strcmp(cmd, "resolve") == 0;
}

static bool is_value_flag(const char *flag) {
    return strcmp(flag, "--account") == 0 ||
           strcmp(flag, "--session-role") == 0 ||
           strcmp(flag, "--timeout") == 0 ||
           strcmp(flag, "--max-runtime") == 0;
}

static Target parse_target(int argc, char **argv) {
    Target t = {0};
    const char *timeout_str = NULL;
    const char *command = NULL;
    const char *subcommand = NULL;

    int limit = argc;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--") == 0) {
            limit = i;
            break;
        }
    }
    for (int i = 1; i < limit; i++) {
        if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0 ||
            strcmp(argv[i], "--version") == 0) {
            return t;
        }
    }

    for (int i = 1; i < limit; i++) {
        const char *arg = argv[i];
        const char *eq = strchr(arg, '=');
        char flag_buf[64];
        const char *flag = arg;
        const char *val = NULL;
        if (eq) {
            size_t flen = (size_t)(eq - arg);
            if (flen < sizeof(flag_buf)) {
                memcpy(flag_buf, arg, flen);
                flag_buf[flen] = '\0';
                flag = flag_buf;
                val = eq + 1;
            }
        }
        if (is_value_flag(flag)) {
            if (!val) {
                if (i + 1 >= limit) return t;
                val = argv[++i];
            }
            if (strcmp(flag, "--account") == 0) {
                t.account = val;
            } else if (strcmp(flag, "--session-role") == 0) {
                t.role = val;
            } else if (strcmp(flag, "--timeout") == 0) {
                timeout_str = val;
            }
        } else if (arg[0] != '-') {
            if (!command) {
                command = arg;
            } else if (strcmp(command, "media") == 0 && !subcommand) {
                subcommand = arg;
            }
        }
    }

    bool is_media_manifest =
        command && strcmp(command, "media") == 0 && subcommand &&
        strcmp(subcommand, "manifest") == 0;
    if (!command || (!is_kept_single(command) && !is_media_manifest)) {
        return t;
    }

    if (timeout_str) {
        char *end = NULL;
        double secs = strtod(timeout_str, &end);
        if (!end || *end != '\0' || !isfinite(secs) || secs <= 0.0) {
            return t;
        }
        double wait = secs + 2.0;
        t.wait_sec = wait < 200.0 ? wait : 200.0;
    } else if (is_media_manifest) {
        t.wait_sec = 200.0;
    } else {
        t.wait_sec = 62.0;
    }

    if (t.role && !valid_role(t.role)) {
        return t;
    }
    t.ok = true;
    return t;
}

static bool resolve_state_dir(char *out, size_t cap) {
    const char *env_dir = getenv("TGCLI_STATE_DIR");
    const char *home = getenv("HOME");
    if (env_dir && env_dir[0] != '\0') {
        if (env_dir[0] == '~' && (env_dir[1] == '/' || env_dir[1] == '\0')) {
            if (!home || !home[0]) return false;
            int n = snprintf(out, cap, "%s%s", home, env_dir + 1);
            return n > 0 && (size_t)n < cap;
        }
        int n = snprintf(out, cap, "%s", env_dir);
        return n > 0 && (size_t)n < cap;
    }
    if (!home || !home[0]) return false;
    int n = snprintf(out, cap, "%s/.local/state/tgcli", home);
    return n > 0 && (size_t)n < cap;
}

typedef struct {
    char alias[128];
    char session[128];
} AliasEntry;

typedef struct {
    char fingerprint[256];
    char py_root[PATH_MAX];
    char python[PATH_MAX];
    char default_session[128];
    AliasEntry aliases[64];
    size_t alias_count;
} ShimMeta;

static bool load_shim_meta(const char *state_dir, ShimMeta *meta) {
    memset(meta, 0, sizeof(*meta));
    char path[PATH_MAX];
    int n = snprintf(path, sizeof(path), "%s/keep/shim.meta", state_dir);
    if (n <= 0 || (size_t)n >= sizeof(path)) return false;

    FILE *f = fopen(path, "r");
    if (!f) return false;
    char line[PATH_MAX + 128];
    while (fgets(line, sizeof(line), f)) {
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
            line[--len] = '\0';
        }
        if (strncmp(line, "fingerprint=", 12) == 0) {
            copy_str(meta->fingerprint, sizeof(meta->fingerprint), line + 12);
        } else if (strncmp(line, "py_root=", 8) == 0) {
            copy_str(meta->py_root, sizeof(meta->py_root), line + 8);
        } else if (strncmp(line, "python=", 7) == 0) {
            copy_str(meta->python, sizeof(meta->python), line + 7);
        } else if (strncmp(line, "default=", 8) == 0) {
            copy_str(meta->default_session, sizeof(meta->default_session), line + 8);
        } else if (strncmp(line, "alias:", 6) == 0 && meta->alias_count < 64) {
            char *eq = strchr(line + 6, '=');
            if (eq) {
                *eq = '\0';
                AliasEntry *e = &meta->aliases[meta->alias_count++];
                copy_str(e->alias, sizeof(e->alias), line + 6);
                copy_str(e->session, sizeof(e->session), eq + 1);
            }
        }
    }
    fclose(f);
    return meta->fingerprint[0] != '\0' || meta->py_root[0] != '\0';
}

static bool compute_fingerprint(const char *py_root, char *out, size_t cap) {
    if (!py_root || !py_root[0]) return false;
    const char *suffixes[3] = {"", "/__init__.py", "/cli.py"};
    out[0] = '\0';
    size_t pos = 0;
    for (int i = 0; i < 3; i++) {
        char path[PATH_MAX];
        int pn = snprintf(path, sizeof(path), "%s%s", py_root, suffixes[i]);
        if (pn <= 0 || (size_t)pn >= sizeof(path)) continue;
        struct stat st;
        if (stat(path, &st) != 0) continue;
#if defined(__APPLE__)
        long long mtime_ns = (long long)st.st_mtimespec.tv_sec * 1000000000LL +
                             (long long)st.st_mtimespec.tv_nsec;
#else
        long long mtime_ns = (long long)st.st_mtim.tv_sec * 1000000000LL +
                             (long long)st.st_mtim.tv_nsec;
#endif
        int wn = snprintf(
            out + pos,
            cap - pos,
            "%s%llu:%lld:%lld",
            pos > 0 ? "|" : "",
            (unsigned long long)st.st_ino,
            mtime_ns,
            (long long)st.st_size
        );
        if (wn <= 0 || (size_t)wn >= cap - pos) return false;
        pos += (size_t)wn;
    }
    return pos > 0;
}

static const char *lookup_session(const ShimMeta *meta, const char *alias_arg) {
    const char *alias = alias_arg;
    if (!alias || !alias[0]) {
        const char *env_acc = getenv("TGCLI_ACCOUNT");
        if (env_acc && env_acc[0]) alias = env_acc;
    }
    if (!alias || !alias[0]) {
        return meta->default_session[0] ? meta->default_session : NULL;
    }
    char lower[128];
    lowercase_copy(lower, sizeof(lower), alias);
    for (size_t i = 0; i < meta->alias_count; i++) {
        if (strcmp(meta->aliases[i].alias, lower) == 0) {
            return meta->aliases[i].session;
        }
    }
    return NULL;
}

static bool write_all(int fd, const char *data, size_t len, bool *epipe_out) {
    size_t off = 0;
    while (off < len) {
        ssize_t n = write(fd, data + off, len - off);
        if (n < 0) {
            if (errno == EINTR) continue;
            if (errno == EPIPE && epipe_out) {
                *epipe_out = true;
                return false;
            }
            return false;
        }
        off += (size_t)n;
    }
    return true;
}

static int hex_val(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return 10 + (c - 'a');
    if (c >= 'A' && c <= 'F') return 10 + (c - 'A');
    return -1;
}

static bool parse_hex4(const char *p, uint32_t *out) {
    uint32_t v = 0;
    for (int i = 0; i < 4; i++) {
        int h = hex_val(p[i]);
        if (h < 0) return false;
        v = (v << 4) | (uint32_t)h;
    }
    *out = v;
    return true;
}

static void skip_ws(const char **pp) {
    const char *p = *pp;
    while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r') p++;
    *pp = p;
}

static bool parse_json_string(const char **pp, Buf *out) {
    const char *p = *pp;
    if (*p != '"') return false;
    p++;
    while (*p && *p != '"') {
        if (*p == '\\') {
            p++;
            switch (*p) {
                case '"':
                case '\\':
                case '/':
                    if (out && !buf_append_char(out, *p)) return false;
                    p++;
                    break;
                case 'b':
                    if (out && !buf_append_char(out, '\b')) return false;
                    p++;
                    break;
                case 'f':
                    if (out && !buf_append_char(out, '\f')) return false;
                    p++;
                    break;
                case 'n':
                    if (out && !buf_append_char(out, '\n')) return false;
                    p++;
                    break;
                case 'r':
                    if (out && !buf_append_char(out, '\r')) return false;
                    p++;
                    break;
                case 't':
                    if (out && !buf_append_char(out, '\t')) return false;
                    p++;
                    break;
                case 'u': {
                    p++;
                    uint32_t cp = 0;
                    if (!parse_hex4(p, &cp)) return false;
                    p += 4;
                    if (cp >= 0xD800 && cp <= 0xDBFF && p[0] == '\\' && p[1] == 'u') {
                        uint32_t low = 0;
                        if (parse_hex4(p + 2, &low) && low >= 0xDC00 && low <= 0xDFFF) {
                            cp = 0x10000 + (((cp - 0xD800) << 10) | (low - 0xDC00));
                            p += 6;
                        }
                    }
                    if (out && !buf_append_utf8(out, cp)) return false;
                    break;
                }
                default:
                    return false;
            }
        } else {
            if (out && !buf_append_char(out, *p)) return false;
            p++;
        }
    }
    if (*p != '"') return false;
    *pp = p + 1;
    return true;
}

static bool skip_json_value(const char **pp);

static bool skip_json_value(const char **pp) {
    skip_ws(pp);
    const char *p = *pp;
    if (*p == '"') return parse_json_string(pp, NULL);
    if (*p == '{' || *p == '[') {
        char close = (*p == '{') ? '}' : ']';
        p++;
        skip_ws(&p);
        if (*p == close) {
            *pp = p + 1;
            return true;
        }
        while (*p) {
            if (close == '}') {
                if (!parse_json_string(&p, NULL)) return false;
                skip_ws(&p);
                if (*p != ':') return false;
                p++;
            }
            if (!skip_json_value(&p)) return false;
            skip_ws(&p);
            if (*p == ',') {
                p++;
                skip_ws(&p);
                continue;
            }
            if (*p == close) {
                *pp = p + 1;
                return true;
            }
            return false;
        }
        return false;
    }
    if (strncmp(p, "true", 4) == 0) {
        *pp = p + 4;
        return true;
    }
    if (strncmp(p, "false", 5) == 0) {
        *pp = p + 5;
        return true;
    }
    if (strncmp(p, "null", 4) == 0) {
        *pp = p + 4;
        return true;
    }
    char *end = NULL;
    (void)strtod(p, &end);
    if (!end || end == p) return false;
    *pp = end;
    return true;
}

typedef struct {
    bool has_exit_code;
    bool declined;
    int exit_code;
    Buf out_buf;
    Buf err_buf;
} Reply;

static bool parse_reply_json(const char *json, Reply *r) {
    memset(r, 0, sizeof(*r));
    const char *p = json;
    skip_ws(&p);
    if (*p != '{') return false;
    p++;
    skip_ws(&p);
    if (*p == '}') return true;

    while (*p) {
        Buf key = {0};
        if (!parse_json_string(&p, &key)) {
            free(key.data);
            return false;
        }
        skip_ws(&p);
        if (*p != ':') {
            free(key.data);
            return false;
        }
        p++;
        skip_ws(&p);

        bool ok = true;
        if (key.data && strcmp(key.data, "exit_code") == 0) {
            char *end = NULL;
            long v = strtol(p, &end, 10);
            if (!end || end == p) {
                ok = false;
            } else {
                r->exit_code = (int)v;
                r->has_exit_code = true;
                p = end;
            }
        } else if (key.data && strcmp(key.data, "stdout") == 0) {
            if (*p == '"') {
                ok = parse_json_string(&p, &r->out_buf);
            } else if (strncmp(p, "null", 4) == 0) {
                p += 4;
            } else {
                ok = false;
            }
        } else if (key.data && strcmp(key.data, "stderr") == 0) {
            if (*p == '"') {
                ok = parse_json_string(&p, &r->err_buf);
            } else if (strncmp(p, "null", 4) == 0) {
                p += 4;
            } else {
                ok = false;
            }
        } else if (key.data && strcmp(key.data, "declined") == 0) {
            if (strncmp(p, "true", 4) == 0) {
                r->declined = true;
                p += 4;
            } else if (strncmp(p, "false", 5) == 0) {
                p += 5;
            } else {
                ok = false;
            }
        } else {
            ok = skip_json_value(&p);
        }
        free(key.data);
        if (!ok) return false;

        skip_ws(&p);
        if (*p == ',') {
            p++;
            skip_ws(&p);
            continue;
        }
        if (*p == '}') {
            return true;
        }
        return false;
    }
    return false;
}

static void exec_fallback(int argc, char **argv, const char *python_bin) {
    const char *py_bin = getenv("TGCLI_PY_BIN");
    if (py_bin && py_bin[0] != '\0') {
        argv[0] = (char *)py_bin;
        execvp(py_bin, argv);
    }

    if (argv[0] && strchr(argv[0], '/')) {
        const char *slash = strrchr(argv[0], '/');
        size_t dir_len = (size_t)(slash - argv[0]);
        char sibling[PATH_MAX];
        if (dir_len + 7 < sizeof(sibling)) {
            memcpy(sibling, argv[0], dir_len);
            memcpy(sibling + dir_len, "/tg-py", 7);
            if (access(sibling, X_OK) == 0) {
                argv[0] = sibling;
                execv(sibling, argv);
            }
        }
    }

    if (python_bin && python_bin[0] != '\0' && access(python_bin, X_OK) == 0) {
        char **py_argv = calloc((size_t)argc + 4, sizeof(char *));
        if (py_argv) {
            py_argv[0] = (char *)python_bin;
            py_argv[1] = "-m";
            py_argv[2] = "tgcli.keep";
            for (int i = 1; i < argc; i++) {
                py_argv[i + 2] = argv[i];
            }
            execv(python_bin, py_argv);
            free(py_argv);
        }
    }

    execvp("tg-py", argv);
    fprintf(stderr, "tg-fast: unable to exec Python fallback\n");
    _exit(127);
}

static bool keep_enabled(void) {
    const char *raw = getenv("TGCLI_KEEP");
    if (!raw) return true;
    while (*raw && isspace((unsigned char)*raw)) raw++;
    if (*raw == '\0') return true;
    char *end = NULL;
    long v = strtol(raw, &end, 10);
    if (!end || end == raw) return false;
    while (*end && isspace((unsigned char)*end)) end++;
    if (*end != '\0' || v <= 0) return false;
    return true;
}

static bool has_json_flag(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--") == 0) break;
        if (strcmp(argv[i], "--json") == 0) return true;
    }
    return false;
}

static int try_fast_path(int argc, char **argv, ShimMeta *meta_out) {
    if (!keep_enabled()) return -1;

    Target t = parse_target(argc, argv);
    if (!t.ok) return -1;

    char state_dir[PATH_MAX];
    if (!resolve_state_dir(state_dir, sizeof(state_dir))) return -1;
    if (!load_shim_meta(state_dir, meta_out)) return -1;

    const char *session = lookup_session(meta_out, t.account);
    if (!session) return -1;

    char sock_name[256];
    if (t.role) {
        char role_lower[128];
        lowercase_copy(role_lower, sizeof(role_lower), t.role);
        int rn = snprintf(sock_name, sizeof(sock_name), "%s@%s", session, role_lower);
        if (rn <= 0 || (size_t)rn >= sizeof(sock_name)) return -1;
    } else {
        copy_str(sock_name, sizeof(sock_name), session);
    }

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    int sn = snprintf(
        addr.sun_path,
        sizeof(addr.sun_path),
        "%s/keep/%s.sock",
        state_dir,
        sock_name
    );
    if (sn <= 0 || (size_t)sn >= sizeof(addr.sun_path)) return -1;

    char fp[256];
    if (!compute_fingerprint(meta_out->py_root, fp, sizeof(fp))) {
        copy_str(fp, sizeof(fp), meta_out->fingerprint);
    }
    if (fp[0] == '\0') return -1;

    Buf req = {0};
    if (!buf_append_str(&req, "{\"argv\":[")) goto fail_req;
    for (int i = 1; i < argc; i++) {
        if (i > 1 && !buf_append_char(&req, ',')) goto fail_req;
        if (!buf_append_json_str(&req, argv[i], strlen(argv[i]))) goto fail_req;
    }
    if (!buf_append_str(&req, "],\"env\":{")) goto fail_req;
    bool first_env = true;
    for (char **ep = environ; ep && *ep; ep++) {
        if (strncmp(*ep, "TGCLI_", 6) != 0) continue;
        const char *eq = strchr(*ep, '=');
        if (!eq) continue;
        if (!first_env && !buf_append_char(&req, ',')) goto fail_req;
        first_env = false;
        if (!buf_append_json_str(&req, *ep, (size_t)(eq - *ep))) goto fail_req;
        if (!buf_append_char(&req, ':')) goto fail_req;
        if (!buf_append_json_str(&req, eq + 1, strlen(eq + 1))) goto fail_req;
    }
    if (!buf_append_str(&req, "},\"fingerprint\":")) goto fail_req;
    if (!buf_append_json_str(&req, fp, strlen(fp))) goto fail_req;
    if (!buf_append_str(&req, "}\n")) goto fail_req;

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) goto fail_req;

    struct timeval tv;
    tv.tv_sec = (time_t)t.wait_sec;
    tv.tv_usec = (suseconds_t)((t.wait_sec - (double)tv.tv_sec) * 1000000.0);
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        goto fail_req;
    }
    if (!write_all(fd, req.data, req.len, NULL)) {
        close(fd);
        goto fail_req;
    }
    free(req.data);
    req.data = NULL;

    Buf resp = {0};
    char chunk[65536];
    for (;;) {
        ssize_t n = recv(fd, chunk, sizeof(chunk), 0);
        if (n > 0) {
            if (!buf_append_bytes(&resp, chunk, (size_t)n)) {
                close(fd);
                free(resp.data);
                return -1;
            }
        } else if (n == 0) {
            break;
        } else if (errno == EINTR) {
            continue;
        } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
            close(fd);
            free(resp.data);
            const char *msg = has_json_flag(argc, argv)
                ? "{\"error\": {\"code\": \"TIMEOUT\", \"message\": \"command timed out waiting for keeper\"}}\n"
                : "error: command timed out waiting for keeper\n";
            if (has_json_flag(argc, argv)) {
                (void)write_all(STDOUT_FILENO, msg, strlen(msg), NULL);
            }
            (void)write_all(STDERR_FILENO, msg, strlen(msg), NULL);
            return 1;
        } else {
            close(fd);
            free(resp.data);
            return -1;
        }
    }
    close(fd);

    if (!resp.data || resp.len == 0) {
        free(resp.data);
        return -1;
    }

    Reply reply;
    bool parsed = parse_reply_json(resp.data, &reply);
    free(resp.data);
    if (!parsed || reply.declined || !reply.has_exit_code) {
        free(reply.out_buf.data);
        free(reply.err_buf.data);
        return -1;
    }

    if (reply.err_buf.len > 0) {
        (void)write_all(STDERR_FILENO, reply.err_buf.data, reply.err_buf.len, NULL);
    }
    bool broken_pipe = false;
    if (reply.out_buf.len > 0) {
        (void)write_all(
            STDOUT_FILENO, reply.out_buf.data, reply.out_buf.len, &broken_pipe
        );
    }
    int code = broken_pipe ? 0 : reply.exit_code;
    free(reply.out_buf.data);
    free(reply.err_buf.data);
    return code;

fail_req:
    free(req.data);
    return -1;
}

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    ShimMeta meta;
    memset(&meta, 0, sizeof(meta));
    int code = try_fast_path(argc, argv, &meta);
    if (code >= 0) {
        return code;
    }
    if (meta.python[0] == '\0') {
        char state_dir[PATH_MAX];
        if (resolve_state_dir(state_dir, sizeof(state_dir))) {
            (void)load_shim_meta(state_dir, &meta);
        }
    }
    exec_fallback(argc, argv, meta.python);
    return 127;
}
