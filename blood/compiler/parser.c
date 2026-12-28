// Tree-sitter's cursor owns private stack storage. Keep it with its tree and
// lend the caller a flat, pre-order stream of named nodes.
#include <tree_sitter/api.h>
#include <stdlib.h>
#include <string.h>

extern const TSLanguage *tree_sitter_javascript(void);

typedef struct {
    TSTree *tree;
    TSTreeCursor cursor;
    uint32_t depth;
    bool end;
} Reader;

typedef struct {
    uint32_t start, end, depth, symbol, error;
} Entry;

Reader *bsh_parse_open(const char *source, size_t length) {
    if (length > UINT32_MAX) return NULL;
    TSParser *parser = ts_parser_new();
    if (!parser) return NULL;
    TSTree *tree = ts_parser_set_language(parser, tree_sitter_javascript())
        ? ts_parser_parse_string(parser, NULL, source, (uint32_t)length) : NULL;
    ts_parser_delete(parser);
    if (!tree) return NULL;
    Reader *reader = calloc(1, sizeof(*reader));
    if (!reader) {
        ts_tree_delete(tree);
        return NULL;
    }
    reader->tree = tree;
    reader->cursor = ts_tree_cursor_new(ts_tree_root_node(tree));
    return reader;
}

void bsh_parse_close(Reader *r) {
    ts_tree_cursor_delete(&r->cursor);
    ts_tree_delete(r->tree);
    free(r);
}

uint32_t bsh_parse_next(Reader *r, Entry *entry) {
    while (!r->end) {
        TSNode node = ts_tree_cursor_current_node(&r->cursor);
        const bool error = ts_node_is_error(node) || ts_node_is_missing(node);
        const bool visible = ts_node_is_named(node) || error;
        if (visible) {
            *entry = (Entry){ts_node_start_byte(node), ts_node_end_byte(node),
                             r->depth, ts_node_symbol(node), error};
        }
        if (ts_tree_cursor_goto_first_child(&r->cursor)) {
            if (visible) r->depth++;
        } else {
            while (!ts_tree_cursor_goto_next_sibling(&r->cursor)) {
                if (!ts_tree_cursor_goto_parent(&r->cursor)) {
                    r->end = true;
                    break;
                }
                if (ts_node_is_named(ts_tree_cursor_current_node(&r->cursor))) r->depth--;
            }
        }
        if (visible) return 1;
    }
    return 0;
}

size_t bsh_parse_kind(uint32_t symbol, char *out, size_t capacity) {
    const char *name = ts_language_symbol_name(tree_sitter_javascript(), (TSSymbol)symbol);
    if (!name) return 0;
    size_t length = strlen(name);
    if (length > capacity) return 0;
    memcpy(out, name, length);
    return length;
}
