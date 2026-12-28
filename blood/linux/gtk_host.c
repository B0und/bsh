#define _GNU_SOURCE
/* Thin GTK4 ABI bridge for the Blood Linux host adapter.
 *
 * All incremental tree state, style calculation, span resolution and press
 * hit-testing live in Blood. This file only owns per-surface GTK objects,
 * translates Blood handles to GtkWidget pointers, applies cached CSS/Pango
 * values Blood computed, and keeps bounded queues of GTK events and commands.
 */
#include <gtk/gtk.h>
#include <pthread.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define BSH_EVENT_CAPACITY 256u
#define BSH_COMMAND_CAPACITY 64u

#define BSH_EVENT_PRESS 1u
#define BSH_EVENT_RESIZE 2u
#define BSH_EVENT_CLOSE 3u

#define BSH_CMD_PRESS 1u
#define BSH_CMD_RESIZE 2u
#define BSH_CMD_SHUTDOWN 3u

#define BSH_WIDGET_CONTAINER 0u
#define BSH_WIDGET_LABEL 1u
#define BSH_WIDGET_SCROLL 2u
#define BSH_WIDGET_INPUT 3u

typedef struct {
    uint32_t kind;
    uint32_t code;
    float a;
    float b;
    float c;
    float d;
} BshEvent;

typedef struct {
    uint32_t start;
    uint32_t end;
    uint32_t color;
    uint32_t flags;
    float size;
    uint32_t weight;
    uint32_t italic;
    float letter_spacing;
    float line_height;
    float line_height_multiple;
} BshSpan;

typedef struct {
    GtkWindow *window;
    GtkWidget *root;
    GtkGesture *click;
    GtkCssProvider *css;
    GdkDisplay *display;
    BshEvent events[BSH_EVENT_CAPACITY];
    uint32_t head;
    uint32_t len;
    uint64_t dropped;
    int32_t last_width;
    int32_t last_height;
    int32_t closed;
    pthread_mutex_t worker_mu;
    pthread_cond_t worker_cv;
    pthread_t worker_thread;
    int32_t worker_started;
    int32_t worker_done;
    BshEvent commands[BSH_COMMAND_CAPACITY];
    uint32_t cmd_head;
    uint32_t cmd_len;
    uint64_t cmd_dropped;
} BshSurface;

extern uint64_t bsh_linux_worker_entry(uint64_t surface, uint64_t startup_box);

typedef struct {
    BshSurface *surface;
    uint64_t startup_box;
} BshWorkerStart;

static gboolean bsh_wake_idle(gpointer data);

static void *bsh_worker_main(void *data) {
    BshWorkerStart *start = (BshWorkerStart *)data;
    BshSurface *s = start->surface;
    uint64_t startup_box = start->startup_box;
    free(start);
    bsh_linux_worker_entry((uint64_t)(uintptr_t)s, startup_box);
    if (s != NULL) {
        pthread_mutex_lock(&s->worker_mu);
        s->worker_done = 1;
        pthread_mutex_unlock(&s->worker_mu);
    }
    g_idle_add_full(G_PRIORITY_HIGH_IDLE, bsh_wake_idle, NULL, NULL);
    return NULL;
}

static BshSurface *bsh_surface(uint64_t handle) {
    return (BshSurface *)(uintptr_t)handle;
}

static GtkWidget *bsh_widget(uint64_t handle) {
    return (GtkWidget *)(uintptr_t)handle;
}

static char *bsh_text(const uint8_t *bytes, size_t len) {
    if (len == 0u || bytes == NULL) return g_strdup("");
    return g_strndup((const char *)bytes, len);
}

static int bsh_dim(float value) {
    if (!(value > 0.0f)) return 0;
    if (value > 1000000.0f) return 1000000;
    return (int)(value + 0.5f);
}

static gboolean bsh_wake_idle(gpointer data) {
    (void)data;
    return G_SOURCE_REMOVE;
}

uint64_t bsh_linux_monotonic_us(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0u;
    return (uint64_t)ts.tv_sec * 1000000u + (uint64_t)ts.tv_nsec / 1000u;
}

static void bsh_push_event(BshSurface *s, uint32_t kind, uint32_t code,
                           float a, float b, float c, float d) {
    if (s == NULL) return;
    if (s->len >= BSH_EVENT_CAPACITY) {
        s->dropped += 1u;
        return;
    }
    uint32_t slot = (s->head + s->len) % BSH_EVENT_CAPACITY;
    s->events[slot].kind = kind;
    s->events[slot].code = code;
    s->events[slot].a = a;
    s->events[slot].b = b;
    s->events[slot].c = c;
    s->events[slot].d = d;
    s->len += 1u;
}

static void on_click_pressed(GtkGestureClick *gesture, int n_press,
                             double x, double y, gpointer data) {
    (void)gesture;
    (void)n_press;
    BshSurface *s = (BshSurface *)data;
    bsh_push_event(s, BSH_EVENT_PRESS, 0u, (float)x, (float)y, 0.0f, 0.0f);
}

static gboolean on_close_request(GtkWindow *window, gpointer data) {
    (void)window;
    BshSurface *s = (BshSurface *)data;
    if (s != NULL) {
        if (!s->closed) bsh_push_event(s, BSH_EVENT_CLOSE, 0u, 0.0f, 0.0f, 0.0f, 0.0f);
    }
    /* The Blood loop closes the surface after it stops and joins the worker. */
    return TRUE;
}

static void bsh_check_size(BshSurface *s) {
    if (s == NULL || s->root == NULL) return;
    int w = gtk_widget_get_width(s->root);
    int h = gtk_widget_get_height(s->root);
    if (w > 0 && h > 0 && (w != s->last_width || h != s->last_height)) {
        s->last_width = w;
        s->last_height = h;
        bsh_push_event(s, BSH_EVENT_RESIZE, 0u, (float)w, (float)h, 0.0f, 0.0f);
    }
}

uint64_t bsh_linux_surface_open(const uint8_t *title, size_t title_len,
                                int32_t width, int32_t height) {
    if (!gtk_init_check()) return 0u;
    BshSurface *s = calloc(1u, sizeof(*s));
    if (s == NULL) return 0u;
    char *title_text = bsh_text(title, title_len);
    GtkWidget *window = gtk_window_new();
    if (window == NULL) {
        g_free(title_text);
        free(s);
        return 0u;
    }
    pthread_mutex_init(&s->worker_mu, NULL);
    pthread_condattr_t attr;
    pthread_condattr_init(&attr);
    pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
    pthread_cond_init(&s->worker_cv, &attr);
    pthread_condattr_destroy(&attr);
    s->window = GTK_WINDOW(window);
    s->last_width = width > 0 ? width : 420;
    s->last_height = height > 0 ? height : 600;
    gtk_window_set_title(s->window, title_text);
    gtk_window_set_default_size(s->window, s->last_width, s->last_height);
    g_free(title_text);

    s->display = gtk_widget_get_display(window);
    s->css = gtk_css_provider_new();
    if (s->display != NULL && s->css != NULL) {
        gtk_style_context_add_provider_for_display(
            s->display, GTK_STYLE_PROVIDER(s->css),
            GTK_STYLE_PROVIDER_PRIORITY_APPLICATION);
    }

    g_signal_connect_data(window, "close-request",
                          G_CALLBACK(on_close_request), s, NULL, (GConnectFlags)0);

    return (uint64_t)(uintptr_t)s;
}

void bsh_linux_surface_close(uint64_t handle) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL) return;
    if (s->worker_started) {
        pthread_join(s->worker_thread, NULL);
        s->worker_started = 0;
    }
    s->closed = 1;
    if (s->window != NULL) {
        s->click = NULL;
        s->root = NULL;
        gtk_window_set_child(s->window, NULL);
        gtk_window_destroy(s->window);
        s->window = NULL;
    }
    if (s->css != NULL) {
        if (s->display != NULL) {
            gtk_style_context_remove_provider_for_display(
                s->display, GTK_STYLE_PROVIDER(s->css));
        }
        g_object_unref(s->css);
        s->css = NULL;
    }
    pthread_cond_destroy(&s->worker_cv);
    pthread_mutex_destroy(&s->worker_mu);
    free(s);
}

static void bsh_detach_click(BshSurface *s) {
    if (s != NULL && s->click != NULL && s->root != NULL) {
        gtk_widget_remove_controller(s->root, GTK_EVENT_CONTROLLER(s->click));
    }
    if (s != NULL) s->click = NULL;
}

static void bsh_attach_click(BshSurface *s, GtkWidget *w) {
    if (s == NULL || w == NULL) return;
    GtkGesture *gesture = gtk_gesture_click_new();
    if (gesture == NULL) return;
    gtk_gesture_single_set_button(GTK_GESTURE_SINGLE(gesture), GDK_BUTTON_PRIMARY);
    gtk_event_controller_set_propagation_phase(GTK_EVENT_CONTROLLER(gesture),
                                                GTK_PHASE_CAPTURE);
    g_signal_connect_data(GTK_EVENT_CONTROLLER(gesture), "pressed",
                          G_CALLBACK(on_click_pressed), s, NULL, (GConnectFlags)0);
    gtk_widget_add_controller(w, GTK_EVENT_CONTROLLER(gesture));
    s->click = gesture;
}

/* The widget that directly owns child widgets: a scrolled window's inner
 * GtkFixed, or the widget itself when it is already a container. */
static GtkWidget *bsh_content_widget(GtkWidget *w) {
    if (w != NULL && GTK_IS_SCROLLED_WINDOW(w)) {
        GtkWidget *child = gtk_scrolled_window_get_child(GTK_SCROLLED_WINDOW(w));
        if (child != NULL && GTK_IS_VIEWPORT(child)) {
            child = gtk_viewport_get_child(GTK_VIEWPORT(child));
        }
        return child;
    }
    return w;
}

static void bsh_detach(GtkWidget *w) {
    if (w == NULL) return;
    GtkWidget *parent = gtk_widget_get_parent(w);
    if (parent == NULL) return;
    if (GTK_IS_FIXED(parent)) {
        gtk_fixed_remove(GTK_FIXED(parent), w);
    } else if (GTK_IS_WINDOW(parent)) {
        gtk_window_set_child(GTK_WINDOW(parent), NULL);
    } else {
        gtk_widget_unparent(w);
    }
}

void bsh_linux_surface_set_root(uint64_t handle, uint64_t widget) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL || s->window == NULL) return;
    GtkWidget *w = bsh_widget(widget);
    if (s->root != w) bsh_detach_click(s);
    if (w == NULL) {
        gtk_window_set_child(s->window, NULL);
        s->root = NULL;
        return;
    }
    gtk_widget_set_hexpand(w, TRUE);
    gtk_widget_set_vexpand(w, TRUE);
    gtk_widget_set_halign(w, GTK_ALIGN_FILL);
    gtk_widget_set_valign(w, GTK_ALIGN_FILL);
    if (s->root != w) {
        if (gtk_widget_get_parent(w) != GTK_WIDGET(s->window)) bsh_detach(w);
        gtk_window_set_child(s->window, w);
    }
    s->root = w;
    if (s->click == NULL) bsh_attach_click(s, w);
    bsh_check_size(s);
}

void bsh_linux_surface_present(uint64_t handle) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL || s->window == NULL) return;
    gtk_window_present(s->window);
}

int32_t bsh_linux_surface_pump(uint64_t handle, uint32_t blocking) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL) return 0;
    GMainContext *context = g_main_context_default();
    if (blocking != 0u) {
        g_main_context_iteration(context, TRUE);
    } else {
        int n = 0;
        while (n < 64 && g_main_context_iteration(context, FALSE)) n += 1;
    }
    bsh_check_size(s);
    return 0;
}

uint64_t bsh_linux_surface_drain_events(uint64_t handle, BshEvent *out, size_t cap) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL || out == NULL || cap == 0u) return 0u;
    uint64_t n = 0u;
    while (s->len > 0u && n < (uint64_t)cap) {
        out[n] = s->events[s->head];
        s->head = (s->head + 1u) % BSH_EVENT_CAPACITY;
        s->len -= 1u;
        n += 1u;
    }
    return n;
}

uint64_t bsh_linux_surface_dropped(uint64_t handle) {
    BshSurface *s = bsh_surface(handle);
    return s == NULL ? 0u : s->dropped;
}

/* Safe from a worker thread: GLib source creation is thread-safe and the
 * callback only wakes the default main context. */
void bsh_linux_surface_wake(uint64_t handle) {
    (void)handle;
    g_idle_add_full(G_PRIORITY_HIGH_IDLE, bsh_wake_idle, NULL, NULL);
}

int32_t bsh_linux_start_worker(uint64_t handle, uint64_t startup_box) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL || s->worker_started) return 0;
    BshWorkerStart *start = malloc(sizeof(*start));
    if (start == NULL) return 0;
    start->surface = s;
    start->startup_box = startup_box;
    if (pthread_create(&s->worker_thread, NULL, bsh_worker_main, start) != 0) {
        free(start);
        return 0;
    }
    s->worker_started = 1;
    return 1;
}

int32_t bsh_linux_worker_post(uint64_t handle, uint32_t kind, uint32_t code,
                              float a, float b, float c, float d) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL) return 0;
    pthread_mutex_lock(&s->worker_mu);
    if (s->cmd_len >= BSH_COMMAND_CAPACITY) {
        s->cmd_dropped += 1u;
        pthread_mutex_unlock(&s->worker_mu);
        return 0;
    }
    uint32_t slot = (s->cmd_head + s->cmd_len) % BSH_COMMAND_CAPACITY;
    s->commands[slot].kind = kind;
    s->commands[slot].code = code;
    s->commands[slot].a = a;
    s->commands[slot].b = b;
    s->commands[slot].c = c;
    s->commands[slot].d = d;
    s->cmd_len += 1u;
    pthread_cond_signal(&s->worker_cv);
    pthread_mutex_unlock(&s->worker_mu);
    return 1;
}

/* Waits for at least one worker command or the optional monotonic timeout,
 * then drains up to out_len commands. */
uint64_t bsh_linux_worker_wait(uint64_t handle, BshEvent *out, size_t out_len,
                               uint32_t timeout_ms) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL || out == NULL || out_len == 0u) return 0u;
    pthread_mutex_lock(&s->worker_mu);
    if (timeout_ms == 0u) {
        while (s->cmd_len == 0u) {
            pthread_cond_wait(&s->worker_cv, &s->worker_mu);
        }
    } else if (s->cmd_len == 0u) {
        struct timespec until;
        clock_gettime(CLOCK_MONOTONIC, &until);
        until.tv_sec += (time_t)(timeout_ms / 1000u);
        until.tv_nsec += (long)(timeout_ms % 1000u) * 1000000L;
        if (until.tv_nsec >= 1000000000L) {
            until.tv_sec += 1;
            until.tv_nsec -= 1000000000L;
        }
        while (s->cmd_len == 0u) {
            int rc = pthread_cond_timedwait(&s->worker_cv, &s->worker_mu, &until);
            if (rc != 0) break;
        }
    }
    if (s->cmd_len == 0u) {
        pthread_mutex_unlock(&s->worker_mu);
        return 0u;
    }
    uint64_t n = 0u;
    while (s->cmd_len > 0u && n < (uint64_t)out_len) {
        out[n] = s->commands[s->cmd_head];
        s->cmd_head = (s->cmd_head + 1u) % BSH_COMMAND_CAPACITY;
        s->cmd_len -= 1u;
        n += 1u;
    }
    pthread_mutex_unlock(&s->worker_mu);
    return n;
}

int32_t bsh_linux_worker_finished(uint64_t handle) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL) return 1;
    pthread_mutex_lock(&s->worker_mu);
    int32_t done = s->worker_done;
    pthread_mutex_unlock(&s->worker_mu);
    return done;
}

void bsh_linux_join_worker(uint64_t handle) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL || !s->worker_started) return;
    pthread_join(s->worker_thread, NULL);
    s->worker_started = 0;
}

uint64_t bsh_linux_widget_new(uint64_t surface, uint32_t kind) {
    BshSurface *s = bsh_surface(surface);
    if (s == NULL || s->closed) return 0u;
    GtkWidget *w = NULL;
    if (kind == BSH_WIDGET_LABEL) {
        w = gtk_label_new("");
        if (w != NULL) {
            GtkLabel *label = GTK_LABEL(w);
            gtk_label_set_selectable(label, FALSE);
            gtk_label_set_use_markup(label, FALSE);
            gtk_label_set_use_underline(label, FALSE);
            gtk_label_set_yalign(label, 0.0f);
            gtk_label_set_xalign(label, 0.0f);
            gtk_label_set_justify(label, GTK_JUSTIFY_LEFT);
        }
    } else if (kind == BSH_WIDGET_SCROLL) {
        GtkWidget *scroll = gtk_scrolled_window_new();
        if (scroll != NULL) {
            gtk_scrolled_window_set_policy(GTK_SCROLLED_WINDOW(scroll),
                                           GTK_POLICY_AUTOMATIC, GTK_POLICY_AUTOMATIC);
            GtkWidget *viewport = gtk_viewport_new(NULL, NULL);
            GtkWidget *content = gtk_fixed_new();
            if (viewport != NULL && content != NULL) {
                gtk_widget_set_halign(viewport, GTK_ALIGN_FILL);
                gtk_widget_set_valign(viewport, GTK_ALIGN_FILL);
                gtk_widget_set_hexpand(viewport, TRUE);
                gtk_widget_set_vexpand(viewport, TRUE);
                gtk_widget_set_halign(content, GTK_ALIGN_START);
                gtk_widget_set_valign(content, GTK_ALIGN_START);
                gtk_widget_set_hexpand(content, FALSE);
                gtk_widget_set_vexpand(content, FALSE);
                gtk_viewport_set_child(GTK_VIEWPORT(viewport), content);
                gtk_scrolled_window_set_child(GTK_SCROLLED_WINDOW(scroll), viewport);
            }
        }
        w = scroll;
    } else if (kind == BSH_WIDGET_INPUT) {
        w = gtk_entry_new();
    } else {
        w = gtk_fixed_new();
    }
    if (w == NULL) return 0u;
    g_object_ref_sink(w);
    gtk_widget_set_halign(w, GTK_ALIGN_START);
    gtk_widget_set_valign(w, GTK_ALIGN_START);
    gtk_widget_set_hexpand(w, FALSE);
    gtk_widget_set_vexpand(w, FALSE);
    return (uint64_t)(uintptr_t)w;
}

void bsh_linux_widget_free(uint64_t handle) {
    GtkWidget *w = bsh_widget(handle);
    if (w == NULL) return;
    bsh_detach(w);
    g_object_unref(w);
}

void bsh_linux_widget_detach(uint64_t handle) {
    bsh_detach(bsh_widget(handle));
}

void bsh_linux_widget_add_class(uint64_t handle, const uint8_t *name, size_t len) {
    GtkWidget *w = bsh_widget(handle);
    if (w == NULL) return;
    char *text = bsh_text(name, len);
    if (text != NULL && text[0] != '\0') gtk_widget_add_css_class(w, text);
    g_free(text);
}

void bsh_linux_surface_set_css(uint64_t handle, const uint8_t *css, size_t len) {
    BshSurface *s = bsh_surface(handle);
    if (s == NULL || s->css == NULL) return;
    char *text = bsh_text(css, len);
    gtk_css_provider_load_from_string(s->css, text);
    g_free(text);
}

void bsh_linux_widget_insert_before(uint64_t parent_handle, uint64_t child_handle,
                                    uint64_t before_handle) {
    GtkWidget *parent = bsh_content_widget(bsh_widget(parent_handle));
    GtkWidget *child = bsh_widget(child_handle);
    GtkWidget *before = bsh_widget(before_handle);
    if (parent == NULL || child == NULL || parent == child) return;
    GtkWidget *old = gtk_widget_get_parent(child);
    if (old != parent) {
        bsh_detach(child);
        if (GTK_IS_FIXED(parent)) {
            gtk_fixed_put(GTK_FIXED(parent), child, 0.0, 0.0);
        } else if (GTK_IS_WINDOW(parent)) {
            gtk_window_set_child(GTK_WINDOW(parent), child);
        } else {
            return;
        }
    }
    if (GTK_IS_FIXED(parent)) {
        GtkWidget *next = NULL;
        if (before != NULL && gtk_widget_get_parent(before) == parent) next = before;
        if (gtk_widget_get_next_sibling(child) != next) {
            gtk_widget_insert_before(child, parent, next);
        }
    }
}

void bsh_linux_widget_place(uint64_t parent_handle, uint64_t child_handle,
                            float x, float y, float width, float height) {
    GtkWidget *parent = bsh_content_widget(bsh_widget(parent_handle));
    GtkWidget *child = bsh_widget(child_handle);
    if (parent == NULL || child == NULL || parent == child) return;
    if (!GTK_IS_FIXED(parent) && !GTK_IS_WINDOW(parent)) return;
    if (gtk_widget_get_parent(child) != parent) {
        bsh_detach(child);
        if (GTK_IS_FIXED(parent)) {
            gtk_fixed_put(GTK_FIXED(parent), child, (double)x, (double)y);
        } else {
            gtk_window_set_child(GTK_WINDOW(parent), child);
        }
    }
    gtk_widget_set_size_request(child, bsh_dim(width), bsh_dim(height));
    if (GTK_IS_FIXED(parent) && gtk_widget_get_parent(child) == parent) {
        gtk_fixed_move(GTK_FIXED(parent), child, (double)x, (double)y);
    }
}

void bsh_linux_widget_set_visible(uint64_t handle, uint32_t visible) {
    GtkWidget *w = bsh_widget(handle);
    if (w == NULL) return;
    gtk_widget_set_visible(w, visible != 0u);
}

void bsh_linux_widget_set_clip(uint64_t handle, uint32_t clip) {
    GtkWidget *w = bsh_widget(handle);
    if (w == NULL) return;
    if (GTK_IS_SCROLLED_WINDOW(w)) return;
    gtk_widget_set_overflow(w, clip != 0u ? GTK_OVERFLOW_HIDDEN : GTK_OVERFLOW_VISIBLE);
}

void bsh_linux_widget_set_scroll_extent(uint64_t handle, float width, float height) {
    GtkWidget *w = bsh_widget(handle);
    if (w == NULL || !GTK_IS_SCROLLED_WINDOW(w)) return;
    GtkWidget *content = bsh_content_widget(w);
    if (content == NULL || !GTK_IS_FIXED(content)) return;
    gtk_widget_set_size_request(content, bsh_dim(width), bsh_dim(height));
}

float bsh_linux_widget_scroll_offset_x(uint64_t handle) {
    GtkWidget *w = bsh_widget(handle);
    if (w == NULL || !GTK_IS_SCROLLED_WINDOW(w)) return 0.0f;
    GtkAdjustment *adj = gtk_scrolled_window_get_hadjustment(GTK_SCROLLED_WINDOW(w));
    return adj == NULL ? 0.0f : (float)gtk_adjustment_get_value(adj);
}

float bsh_linux_widget_scroll_offset_y(uint64_t handle) {
    GtkWidget *w = bsh_widget(handle);
    if (w == NULL || !GTK_IS_SCROLLED_WINDOW(w)) return 0.0f;
    GtkAdjustment *adj = gtk_scrolled_window_get_vadjustment(GTK_SCROLLED_WINDOW(w));
    return adj == NULL ? 0.0f : (float)gtk_adjustment_get_value(adj);
}

void bsh_linux_label_set_content(uint64_t handle, const uint8_t *text, size_t len,
                                 const BshSpan *spans, size_t span_count,
                                 uint32_t align, uint32_t wrap, uint32_t max_lines) {
    GtkWidget *w = bsh_widget(handle);
    if (w == NULL || !GTK_IS_LABEL(w)) return;
    GtkLabel *label = GTK_LABEL(w);
    char *body = bsh_text(text, len);
    gtk_label_set_text(label, body);

    PangoAttrList *attrs = pango_attr_list_new();
    if (attrs != NULL) {
        for (size_t i = 0u; i < span_count; i += 1u) {
            BshSpan sp = spans[i];
            uint32_t start = sp.start;
            uint32_t end = sp.end;
            if (start >= len) continue;
            if (end > len) end = (uint32_t)len;
            if (start >= end) continue;
            uint32_t c = sp.color;
            guint16 red = (guint16)(((c >> 24u) & 0xffu) * 257u);
            guint16 green = (guint16)(((c >> 16u) & 0xffu) * 257u);
            guint16 blue = (guint16)(((c >> 8u) & 0xffu) * 257u);
            guint16 alpha = (guint16)((c & 0xffu) * 257u);

            PangoAttribute *a = pango_attr_foreground_new(red, green, blue);
            a->start_index = start; a->end_index = end; pango_attr_list_insert(attrs, a);
            a = pango_attr_foreground_alpha_new(alpha);
            a->start_index = start; a->end_index = end; pango_attr_list_insert(attrs, a);
            double px = (double)sp.size;
            if (!(px > 0.0)) px = 16.0;
            if (px > 4096.0) px = 4096.0;
            int size_units = (int)(px * (double)PANGO_SCALE + 0.5);
            if (size_units < 1) size_units = PANGO_SCALE;
            a = pango_attr_size_new_absolute(size_units);
            a->start_index = start; a->end_index = end; pango_attr_list_insert(attrs, a);
            a = pango_attr_weight_new((PangoWeight)sp.weight);
            a->start_index = start; a->end_index = end; pango_attr_list_insert(attrs, a);
            a = pango_attr_style_new(sp.italic != 0u ? PANGO_STYLE_ITALIC : PANGO_STYLE_NORMAL);
            a->start_index = start; a->end_index = end; pango_attr_list_insert(attrs, a);
            if (sp.letter_spacing != 0.0f) {
                double spacing_px = (double)sp.letter_spacing;
                if (spacing_px > 4096.0) spacing_px = 4096.0;
                if (spacing_px < -4096.0) spacing_px = -4096.0;
                int spacing = (int)(spacing_px * (double)PANGO_SCALE +
                                    (spacing_px >= 0.0 ? 0.5 : -0.5));
                a = pango_attr_letter_spacing_new(spacing);
                a->start_index = start; a->end_index = end; pango_attr_list_insert(attrs, a);
            }
            if (sp.line_height > 0.0f) {
                double height_px = (double)sp.line_height;
                if (height_px > 4096.0) height_px = 4096.0;
                int height = (int)(height_px * (double)PANGO_SCALE + 0.5);
                if (height > 0) {
                    a = pango_attr_line_height_new_absolute(height);
                    a->start_index = start; a->end_index = end; pango_attr_list_insert(attrs, a);
                }
            } else if (sp.line_height_multiple > 0.0f) {
                a = pango_attr_line_height_new((double)sp.line_height_multiple);
                a->start_index = start; a->end_index = end; pango_attr_list_insert(attrs, a);
            }
        }
        gtk_label_set_attributes(label, attrs);
        pango_attr_list_unref(attrs);
    }

    gboolean should_wrap = wrap != 0u;
    if (max_lines == 1u) should_wrap = FALSE;
    gtk_label_set_wrap(label, should_wrap);
    gtk_label_set_wrap_mode(label, PANGO_WRAP_WORD_CHAR);
    gtk_label_set_lines(label, max_lines > 0u ? (int)max_lines : -1);
    gtk_label_set_ellipsize(label, max_lines > 0u ? PANGO_ELLIPSIZE_END : PANGO_ELLIPSIZE_NONE);
    if (align == 1u) {
        gtk_label_set_justify(label, GTK_JUSTIFY_CENTER);
        gtk_label_set_xalign(label, 0.5f);
    } else if (align == 2u) {
        gtk_label_set_justify(label, GTK_JUSTIFY_RIGHT);
        gtk_label_set_xalign(label, 1.0f);
    } else if (align == 3u) {
        gtk_label_set_justify(label, GTK_JUSTIFY_FILL);
        gtk_label_set_xalign(label, 0.0f);
    } else {
        gtk_label_set_justify(label, GTK_JUSTIFY_LEFT);
        gtk_label_set_xalign(label, 0.0f);
    }
    g_free(body);
}
