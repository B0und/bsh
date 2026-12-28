#!/usr/bin/env python3
"""Reproducible rewrite inventory for Native Shell's original Rust sources.

Reads the committed tree at PINNED_COMMIT with git (stdlib Python only), maps
each tracked .rs file to exactly one testable migration area, and fails if any
file is omitted or matched more than once. Progress is hand-written data below
and is never inferred from file counts or from translated Blood files.

Examples:
    python3 blood/coverage.py --check
    python3 blood/coverage.py --markdown
    python3 blood/coverage.py --json
    python3 blood/coverage.py --json --area core-renderer
    python3 blood/coverage.py --paths --area core-renderer
    python3 blood/coverage.py --check --write-markdown
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = Path(__file__).resolve().parent / "COVERAGE.md"
PINNED_COMMIT = "73a65255a7e7efd6df5344f8e415e7b1a46295f0"

# Files whose content is generated from another source. They still count as
# original Rust tree files, but are not hand-ported logic.
GENERATED_FILES = {
    "crates/nsh-core/src/css_named.rs",
    "crates/nsh-core/src/tailwind/palette.rs",
}

# Hand-maintained progress. This is deliberately independent of path matching
# and never derived from the number of .blood files in the checkout.
MANUAL_PROGRESS = [
    {
        "id": "counter-experiment",
        "area": None,
        "status": "experiment",
        "note": (
            "blood/counter runs a standalone Blood counter. It exercises Blood's "
            "UI toolkit and bypasses JSX, QuickJS, the Native Shell renderer and "
            "native backends, so it completes no inventory area."
        ),
    },
    {
        "id": "core-values-draft",
        "area": "core-values",
        "status": "in-progress",
        "note": (
            "Tracked Blood drafts exist under blood/core (color, color_extra, geometry, "
            "units, transform, list_diff, text_edit). No exit check or parity run "
            "has been recorded."
        ),
    },
    {
        "id": "core-reactivity-draft",
        "area": "core-reactivity",
        "status": "in-progress",
        "note": "blood/core/reactive.blood is a draft; Rust's reactive suite is the exit check.",
    },
    {
        "id": "core-renderer-scene-draft",
        "area": "core-renderer",
        "status": "in-progress",
        "note": (
            "blood/core/scene.blood and measure.blood are local drafts in the shared "
            "checkout; no shadow-tree, layout or mount-batch parity is recorded."
        ),
    },
    {
        "id": "compiler-draft",
        "area": "compiler-bindings",
        "status": "in-progress",
        "note": (
            "blood/compiler parser/lower work is local to the shared checkout; the "
            "bundler fixtures and generated declarations have not been compared."
        ),
    },
    {
        "id": "js-vm-draft",
        "area": "js-runtime",
        "status": "in-progress",
        "note": (
            "blood/js/vm.blood and the QuickJS bridge are local drafts; no nsh-js or "
            "engine parity fixture is recorded."
        ),
    },
]

# Every tracked .rs file is matched by exactly one group below. A pattern is:
#   - a directory prefix ending in '/'
#   - an exact repository-relative path
#   - a fnmatch glob (contains '*' or '?')
#   - 're:' followed by a Python regular expression matched with fullmatch
AREAS = [
    {
        "id": "fixtures-compat",
        "name": "Compatibility fixtures & Rust consumer corpus",
        "unit": "A/K",
        "priority": 1,
        "summary": "Scripts and small Rust consumer apps that freeze the public surface and examples.",
        "depends_on": ["toolchain-cli", "test-harness", "base-controls", "core-elements", "engine-runtime"],
        "test_commands": ["cargo xtask compat", "cargo test --workspace"],
        "fixtures": [
            "tests/compat/examples/counter.txt",
            "tests/compat/examples/desktop.txt",
            "tests/compat/examples/gallery.txt",
            "tests/compat/examples/hopper.txt",
            "tests/compat/cases/",
            "tests/compat/rust/",
            "tests/web/",
        ],
        "groups": [
            {"id": "tests-rust", "name": "Rust fixtures under tests/", "paths": ["tests/"]},
        ],
    },
    {
        "id": "examples-consumers",
        "name": "Rust examples & gallery consumers",
        "unit": "K",
        "priority": 3,
        "summary": "Rust-hosted example apps that exercise public Rust APIs and gallery behaviour.",
        "depends_on": ["core-elements", "base-controls", "base-workspace-layout", "base-data-views", "js-runtime", "engine-runtime", "platform-gpui"],
        "test_commands": [
            "cargo test --workspace",
            "(cd examples/embed-gpui && cargo test)",
            "./target/debug/nsh test examples/gallery",
        ],
        "fixtures": [
            "examples/gallery-rs/*.test.tsx",
            "examples/counter/App.test.tsx",
            "examples/rust-exports/",
            "examples/post-editor/",
            "examples/tasks-rs/",
            "examples/embed-gpui/",
        ],
        "groups": [
            {"id": "gallery-rs", "name": "gallery-rs Rust demos", "paths": ["examples/gallery-rs/"]},
            {"id": "embed-gpui", "name": "GPUI embedding example", "paths": ["examples/embed-gpui/"]},
            {"id": "tasks-rs", "name": "tasks-rs example", "paths": ["examples/tasks-rs/"]},
            {"id": "rust-exports", "name": "rust-exports example", "paths": ["examples/rust-exports/"]},
            {"id": "post-editor", "name": "post-editor example", "paths": ["examples/post-editor/"]},
        ],
    },
    {
        "id": "test-harness",
        "name": "Headless test harness, selectors, trace and test agent",
        "unit": "J",
        "priority": 2,
        "summary": "nsh-testing: headless engine driver, screen model, steps, trace, test module and agent.",
        "depends_on": ["core-renderer", "core-elements", "core-services", "engine-runtime", "dev-server", "compiler-bindings"],
        "test_commands": ["cargo test -p nsh-testing --all-features"],
        "fixtures": [
            "crates/nsh-testing/tests/testing/",
            "crates/nsh-testing/src/tests/",
            "tests/compat/examples/",
        ],
        "groups": [
            {"id": "driver", "name": "Headless driver, screen and trace", "paths": [
                "crates/nsh-testing/src/headless/",
                "crates/nsh-testing/src/root.rs",
                "crates/nsh-testing/src/screen.rs",
                "crates/nsh-testing/src/selector.rs",
                "crates/nsh-testing/src/trace.rs",
                "crates/nsh-testing/src/failure.rs",
                "crates/nsh-testing/src/duration.rs",
                "crates/nsh-testing/src/storage.rs",
                "crates/nsh-testing/src/menu.rs",
                "crates/nsh-testing/src/drag.rs",
                "crates/nsh-testing/src/touch.rs",
                "crates/nsh-testing/src/pick_protocol.rs",
                "crates/nsh-testing/src/style_protocol.rs",
                "crates/nsh-testing/src/window_json.rs",
                "crates/nsh-testing/src/values.rs",
                "crates/nsh-testing/src/lib.rs",
            ]},
            {"id": "js-runner-agent", "name": "JS test runner, page host and real-host agent", "paths": [
                "crates/nsh-testing/src/agent.rs",
                "crates/nsh-testing/src/agent/",
                "crates/nsh-testing/src/driver.rs",
                "crates/nsh-testing/src/module.rs",
                "crates/nsh-testing/src/page_host.rs",
                "crates/nsh-testing/src/run.rs",
                "crates/nsh-testing/src/runner.rs",
            ]},
            {"id": "tests", "name": "Harness tests", "paths": [
                "crates/nsh-testing/src/tests/",
                "crates/nsh-testing/tests/",
            ]},
        ],
    },
    {
        "id": "core-values",
        "name": "Core values: units, geometry, color, transforms, text indices, IDs and keyed lists",
        "unit": "B",
        "priority": 1,
        "summary": "Pure value types and algorithms with no platform dependency; first Rust foundation to port.",
        "depends_on": [],
        "test_commands": ["cargo test -p nsh-core"],
        "fixtures": [
            "crates/nsh-core/src/geometry/tests.rs",
            "crates/nsh-core/src/flatten_tests.rs",
            "crates/nsh-core/src/list_diff.rs",
            "blood/core/color.blood",
            "blood/core/geometry.blood",
            "blood/core/units.blood",
            "blood/core/transform.blood",
            "blood/core/text_edit.blood",
        ],
        "groups": [
            {"id": "geometry", "name": "Geometry, units and shapes", "paths": [
                "crates/nsh-core/src/geometry/",
                "crates/nsh-core/src/shape.rs",
            ]},
            {"id": "values", "name": "Color, time, sizes and IDs", "paths": [
                "crates/nsh-core/src/color.rs",
                "crates/nsh-core/src/transform.rs",
                "crates/nsh-core/src/time.rs",
                "crates/nsh-core/src/byte_size.rs",
                "crates/nsh-core/src/id_table.rs",
                "crates/nsh-core/src/chunked_slab.rs",
                "crates/nsh-core/src/words.rs",
                "crates/nsh-core/src/text_edit.rs",
            ]},
            {"id": "keyed-lists-mounting", "name": "Keyed list changes and flattened mounting", "paths": [
                "crates/nsh-core/src/list_diff.rs",
                "crates/nsh-core/src/flatten.rs",
                "crates/nsh-core/src/flatten_tests.rs",
            ]},
        ],
    },
    {
        "id": "core-reactivity",
        "name": "Core reactive graph, resources and Rust component signals",
        "unit": "C",
        "priority": 1,
        "summary": "Dynamic dependency tracking, memos, effects, owners, context and resource state.",
        "depends_on": ["core-values"],
        "test_commands": ["cargo test -p nsh-core reactive", "cargo test -p nsh-core"],
        "fixtures": [
            "crates/nsh-core/src/reactive/tests.rs",
            "crates/nsh-core/src/element/reactive/tests.rs",
            "blood/core/reactive.blood",
        ],
        "groups": [
            {"id": "graph", "name": "Reactive graph and core tests", "paths": [
                "crates/nsh-core/src/reactive.rs",
                "crates/nsh-core/src/reactive/",
                "crates/nsh-core/src/resource.rs",
            ]},
            {"id": "rust-signals", "name": "Signals and resources for Rust components", "paths": [
                "crates/nsh-core/src/element/reactive.rs",
                "crates/nsh-core/src/element/reactive/",
                "crates/nsh-core/src/element/resource.rs",
            ]},
        ],
    },
    {
        "id": "core-styles",
        "name": "Styles, CSS values, effects, grid syntax and Tailwind",
        "unit": "D",
        "priority": 2,
        "summary": "Style model and resolution shared by CSS strings, Tailwind classes and typed Rust styles.",
        "depends_on": ["core-values"],
        "test_commands": ["cargo test -p nsh-core"],
        "fixtures": [
            "crates/nsh-core/src/tailwind/tests.rs",
            "crates/nsh-core/src/core/tests/styles.rs",
            "crates/nsh-core/src/core/tests/part_class_tokens.rs",
            "crates/nsh-core/src/core/tests/resolved_style_cache.rs",
            "docs/dev/styles.md",
        ],
        "groups": [
            {"id": "css-style", "name": "CSS syntax, style values, effects and grid", "paths": [
                "crates/nsh-core/src/css.rs",
                "crates/nsh-core/src/css_named.rs",
                "crates/nsh-core/src/style.rs",
                "crates/nsh-core/src/effects.rs",
                "crates/nsh-core/src/grid.rs",
            ]},
            {"id": "tailwind", "name": "Tailwind utilities, palette and theme", "paths": [
                "crates/nsh-core/src/tailwind/",
            ]},
            {"id": "core-resolution", "name": "Style resolution and class application in the core", "paths": [
                "crates/nsh-core/src/core/style.rs",
                "crates/nsh-core/src/core/classes.rs",
            ]},
            {"id": "typed-styles", "name": "Typed Rust styles, tokens and palette", "paths": [
                "crates/nsh-core/src/element/style.rs",
                "crates/nsh-core/src/element/tokens.rs",
                "crates/nsh-core/src/element/tokens/",
                "crates/nsh-core/src/element/palette.rs",
            ]},
            {"id": "tests", "name": "Style tests in core", "paths": [
                "crates/nsh-core/src/core/tests/styles.rs",
                "crates/nsh-core/src/core/tests/part_class_tokens.rs",
                "crates/nsh-core/src/core/tests/resolved_style_cache.rs",
            ]},
        ],
    },
    {
        "id": "core-renderer",
        "name": "Core shadow tree, layout, text, lists, scrolling and mount batches",
        "unit": "D",
        "priority": 2,
        "summary": "The engine-side renderer model: ops to shadow tree, layout, text merging, overlays and mount batches.",
        "depends_on": ["core-values", "core-reactivity", "core-styles"],
        "test_commands": ["cargo test -p nsh-core", "cargo test -p nsh-testing --all-features", "./target/debug/nsh test examples/counter --trace"],
        "fixtures": [
            "crates/nsh-core/src/core/tests/",
            "crates/nsh-core/tests/scroll_compat.rs",
            "crates/nsh-core/tests/attachment_compat.rs",
            "tests/compat/examples/counter.txt",
            "tests/compat/examples/desktop.txt",
        ],
        "groups": [
            {"id": "tree-mount-commit", "name": "Ops, shadow tree, batching, mounting and frame phases", "paths": [
                "crates/nsh-core/src/core/apply.rs",
                "crates/nsh-core/src/core/commit.rs",
                "crates/nsh-core/src/core/config.rs",
                "crates/nsh-core/src/core/helpers.rs",
                "crates/nsh-core/src/core/mod.rs",
                "crates/nsh-core/src/core/mount.rs",
                "crates/nsh-core/src/core/nodes.rs",
                "crates/nsh-core/src/core/order.rs",
                "crates/nsh-core/src/core/phases.rs",
                "crates/nsh-core/src/core/tree.rs",
                "crates/nsh-core/src/mount.rs",
                "crates/nsh-core/src/ops.rs",
                "crates/nsh-core/src/detach_batch.rs",
            ]},
            {"id": "layout-text", "name": "Layout, measurement, fonts and text merging", "paths": [
                "crates/nsh-core/src/core/cull.rs",
                "crates/nsh-core/src/core/cut_text.rs",
                "crates/nsh-core/src/core/edge_pin.rs",
                "crates/nsh-core/src/core/follow.rs",
                "crates/nsh-core/src/core/fonts.rs",
                "crates/nsh-core/src/core/frames.rs",
                "crates/nsh-core/src/core/layout.rs",
                "crates/nsh-core/src/core/layout_cache.rs",
                "crates/nsh-core/src/core/layout_scope.rs",
                "crates/nsh-core/src/core/layout_tree.rs",
                "crates/nsh-core/src/core/measure.rs",
                "crates/nsh-core/src/core/pace.rs",
                "crates/nsh-core/src/core/parent_viewport.rs",
                "crates/nsh-core/src/core/resize_anchor.rs",
                "crates/nsh-core/src/core/sticky.rs",
                "crates/nsh-core/src/core/terminal_layout.rs",
                "crates/nsh-core/src/core/text.rs",
                "crates/nsh-core/src/core/text_measure.rs",
                "crates/nsh-core/src/core/ui_scale.rs",
                "crates/nsh-core/src/core/viewport.rs",
                "crates/nsh-core/src/text.rs",
                "crates/nsh-core/src/text/",
            ]},
            {"id": "lists-scroll-overlays", "name": "Lists, virtualization, scrolling, selection, shared elements and overlays", "paths": [
                "crates/nsh-core/src/core/list.rs",
                "crates/nsh-core/src/core/list_motion.rs",
                "crates/nsh-core/src/core/lists.rs",
                "crates/nsh-core/src/core/overlay.rs",
                "crates/nsh-core/src/core/scrollbars.rs",
                "crates/nsh-core/src/core/shared.rs",
                "crates/nsh-core/src/core/shared_layout.rs",
                "crates/nsh-core/src/core/watch.rs",
                "crates/nsh-core/src/overlay.rs",
                "crates/nsh-core/src/scroll.rs",
                "crates/nsh-core/src/scroll/",
                "crates/nsh-core/src/selection.rs",
                "crates/nsh-core/src/selection/",
                "crates/nsh-core/src/navigation.rs",
            ]},
            {"id": "input-focus", "name": "Pointer, focus, drag, touch, view props and native windows", "paths": [
                "crates/nsh-core/src/core/drag.rs",
                "crates/nsh-core/src/core/focus.rs",
                "crates/nsh-core/src/core/focus_ring.rs",
                "crates/nsh-core/src/core/hot_focus.rs",
                "crates/nsh-core/src/core/input.rs",
                "crates/nsh-core/src/core/props.rs",
                "crates/nsh-core/src/core/relations.rs",
                "crates/nsh-core/src/core/selection_ends.rs",
                "crates/nsh-core/src/core/touch.rs",
                "crates/nsh-core/src/core/windows.rs",
                "crates/nsh-core/src/input.rs",
                "crates/nsh-core/src/drag.rs",
                "crates/nsh-core/src/props.rs",
            ]},
            {"id": "core-services-state", "name": "Core service injection and web evaluation state", "paths": [
                "crates/nsh-core/src/core/services.rs",
                "crates/nsh-core/src/core/web_evaluation.rs",
            ]},
            {"id": "tests", "name": "Core renderer tests", "paths": [
                "re:crates/nsh-core/src/core/tests/(?!animation\\.rs$|shared_motion\\.rs$|styles\\.rs$|part_class_tokens\\.rs$|resolved_style_cache\\.rs$|images\\.rs$|rgba_image_sizes\\.rs$|canvas_draw\\.rs$|asset_variants\\.rs$|web\\.rs$|download_decisions\\.rs$|rust_.*\\.rs$|component_host\\.rs$|components\\.rs$).*\\.rs",
                "crates/nsh-core/tests/attachment_compat.rs",
                "crates/nsh-core/tests/scroll_compat.rs",
            ]},
        ],
    },
    {
        "id": "core-animation",
        "name": "Animation graph and view transitions",
        "unit": "D",
        "priority": 3,
        "summary": "Native animation graph, motion drivers and per-view layout/transition animation.",
        "depends_on": ["core-values", "core-renderer", "core-styles"],
        "test_commands": ["cargo test -p nsh-core"],
        "fixtures": [
            "crates/nsh-core/src/transition/motion_tests.rs",
            "crates/nsh-core/src/core/tests/animation.rs",
            "crates/nsh-core/src/core/tests/shared_motion.rs",
            "docs/dev/animation.md",
            "examples/bench/jank/",
        ],
        "groups": [
            {"id": "graph-drivers", "name": "Animation graph, motion, reach and animator", "paths": [
                "crates/nsh-core/src/animation/",
            ]},
            {"id": "transitions", "name": "Per-view transitions and keyframes", "paths": [
                "crates/nsh-core/src/transition.rs",
                "crates/nsh-core/src/transition/",
            ]},
            {"id": "tests", "name": "Core animation tests", "paths": [
                "crates/nsh-core/src/core/tests/animation.rs",
                "crates/nsh-core/src/core/tests/shared_motion.rs",
            ]},
        ],
    },
    {
        "id": "core-media",
        "name": "Images, SVG, canvas, shaders and GPU view values",
        "unit": "D/I",
        "priority": 3,
        "summary": "Image loading/caching, SVG rasterization, canvas damage/render, shader compilation and GPU value types.",
        "depends_on": ["core-values", "core-styles", "core-renderer"],
        "test_commands": ["cargo test -p nsh-core --features svg,shader,glsl,animation,loader", "cargo test -p nsh-core"],
        "fixtures": [
            "crates/nsh-core/src/image/",
            "crates/nsh-core/src/svg/tests.rs",
            "crates/nsh-core/tests/svg_parse_limits.rs",
            "crates/nsh-core/src/core/tests/images.rs",
            "crates/nsh-core/src/core/tests/canvas_draw.rs",
            "docs/dev/images.md",
            "docs/dev/canvas.md",
            "docs/dev/shaders.md",
            "docs/dev/gpu-views.md",
        ],
        "groups": [
            {"id": "images", "name": "Image memory, headers, cache, loader and animation", "paths": [
                "crates/nsh-core/src/image.rs",
                "crates/nsh-core/src/image/",
            ]},
            {"id": "svg", "name": "SVG sniffing, limits, references and rasterization", "paths": [
                "crates/nsh-core/src/svg/",
                "crates/nsh-core/src/svg_off.rs",
                "crates/nsh-core/tests/svg_parse_limits.rs",
            ]},
            {"id": "canvas", "name": "Canvas operations, damage, hit testing and tiles", "paths": [
                "crates/nsh-core/src/canvas.rs",
                "crates/nsh-core/src/canvas/",
                "crates/nsh-core/src/core/canvas_render.rs",
            ]},
            {"id": "shader-gpu", "name": "Shader compiler and GPU view registration values", "paths": [
                "crates/nsh-core/src/shader.rs",
                "crates/nsh-core/src/gpu.rs",
            ]},
            {"id": "media-sources", "name": "Audio/video media source helpers", "paths": [
                "crates/nsh-core/src/core/audio_source.rs",
                "crates/nsh-core/src/core/temp_media.rs",
                "crates/nsh-core/src/core/video_source.rs",
            ]},
            {"id": "tests", "name": "Core media tests", "paths": [
                "crates/nsh-core/src/core/tests/images.rs",
                "crates/nsh-core/src/core/tests/rgba_image_sizes.rs",
                "crates/nsh-core/src/core/tests/canvas_draw.rs",
                "crates/nsh-core/src/core/tests/asset_variants.rs",
            ]},
        ],
    },
    {
        "id": "core-elements",
        "name": "Core Rust element and component model",
        "unit": "D",
        "priority": 3,
        "summary": "Element builders, components, props, events, callbacks, classes, JS values and host element APIs.",
        "depends_on": ["core-values", "core-reactivity", "core-styles", "core-renderer"],
        "test_commands": ["cargo test -p nsh-core"],
        "fixtures": [
            "crates/nsh-core/src/core/tests/rust_*.rs",
            "crates/nsh-core/src/core/tests/component_host.rs",
            "crates/nsh-core/src/core/tests/components.rs",
            "examples/rust-exports/",
            "examples/post-editor/",
        ],
        "groups": [
            {"id": "element-api", "name": "Element builders, props, events, components and host APIs", "paths": [
                "re:crates/nsh-core/src/element/(?!reactive\\.rs$|reactive/|resource\\.rs$|style\\.rs$|tokens\\.rs$|tokens/|palette\\.rs$|description\\.rs$).*\\.rs",
            ]},
            {"id": "core-component-host", "name": "Component instances, render callbacks, slots and views in the core", "paths": [
                "crates/nsh-core/src/core/components.rs",
                "crates/nsh-core/src/core/views.rs",
                "crates/nsh-core/src/core/slots.rs",
                "crates/nsh-core/src/core/renders.rs",
            ]},
            {"id": "tests", "name": "Rust component and element tests", "paths": [
                "re:crates/nsh-core/src/core/tests/(rust_.*|component_host|components)\\.rs$",
            ]},
        ],
    },
    {
        "id": "core-services",
        "name": "Core host services, platform-facing APIs and shared registries",
        "unit": "D/G",
        "priority": 3,
        "summary": "Capabilities, host channels, files, clipboard, notifications, desktop/mobile services, webviews and platform traits.",
        "depends_on": ["core-values", "core-renderer", "core-media", "core-elements"],
        "test_commands": ["cargo test -p nsh-core"],
        "fixtures": [
            "crates/nsh-core/src/core/tests/web.rs",
            "crates/nsh-core/src/core/tests/download_decisions.rs",
            "crates/nsh-core/src/actions/platform_tests.rs",
            "crates/nsh-core/src/pooled_tls_tests.rs",
            "crates/nsh-core/src/webview/",
        ],
        "groups": [
            {"id": "capabilities-platform", "name": "Capabilities, platform traits, main thread and prelude", "paths": [
                "crates/nsh-core/src/access.rs",
                "crates/nsh-core/src/platform.rs",
                "crates/nsh-core/src/platform/",
                "crates/nsh-core/src/main_thread.rs",
                "crates/nsh-core/src/prelude.rs",
                "crates/nsh-core/src/lib.rs",
                "crates/nsh-core/src/fake.rs",
                "crates/nsh-core/src/pooled_tls.rs",
                "crates/nsh-core/src/pooled_tls_tests.rs",
            ]},
            {"id": "desktop-mobile", "name": "Desktop windows, mobile APIs, lifecycle and shortcuts", "paths": [
                "crates/nsh-core/src/desktop.rs",
                "crates/nsh-core/src/desktop/",
                "crates/nsh-core/src/mobile.rs",
                "crates/nsh-core/src/actions.rs",
                "crates/nsh-core/src/keyboard.rs",
                "crates/nsh-core/src/keymap.rs",
                "crates/nsh-core/src/single_instance.rs",
                "crates/nsh-core/src/restart.rs",
                "crates/nsh-core/src/system_proxy.rs",
                "crates/nsh-core/src/log_file.rs",
            ]},
            {"id": "host-io", "name": "Host channel, files, clipboard, sharing, storage and URLs", "paths": [
                "crates/nsh-core/src/host_channel.rs",
                "crates/nsh-core/src/app_dirs.rs",
                "crates/nsh-core/src/filesystem.rs",
                "crates/nsh-core/src/file_dialog.rs",
                "crates/nsh-core/src/file_type.rs",
                "crates/nsh-core/src/clipboard.rs",
                "crates/nsh-core/src/share_text.rs",
                "crates/nsh-core/src/storage.rs",
                "crates/nsh-core/src/open_url.rs",
                "crates/nsh-core/src/picker.rs",
                "crates/nsh-core/src/url_host.rs",
                "crates/nsh-core/src/url_scheme.rs",
                "crates/nsh-core/src/web_resource.rs",
            ]},
            {"id": "media-system", "name": "Audio, media session, notifications and websockets", "paths": [
                "crates/nsh-core/src/audio.rs",
                "crates/nsh-core/src/media_session.rs",
                "crates/nsh-core/src/notifications.rs",
                "crates/nsh-core/src/websocket.rs",
            ]},
            {"id": "webview", "name": "Web view downloads and coordination", "paths": [
                "crates/nsh-core/src/webview.rs",
                "crates/nsh-core/src/webview/",
            ]},
            {"id": "tests", "name": "Host service tests", "paths": [
                "crates/nsh-core/src/actions/platform_tests.rs",
                "crates/nsh-core/src/core/tests/web.rs",
                "crates/nsh-core/src/core/tests/download_decisions.rs",
            ]},
        ],
    },
    {
        "id": "core-runtime",
        "name": "Core runtime module specs & i18n",
        "unit": "G",
        "priority": 3,
        "summary": "Rust-side specs for nsh runtime modules, updater JS face, extensions and i18n catalogs.",
        "depends_on": ["core-services", "core-elements", "core-reactivity", "packages-updates"],
        "test_commands": ["cargo test -p nsh-core -p nsh-i18n"],
        "fixtures": [
            "crates/nsh-core/src/runtime/",
            "crates/nsh-i18n/",
            "crates/nsh-engine/tests/engine/host_modules.rs",
            "crates/nsh-engine/tests/engine/runtime.rs",
            "crates/nsh-engine/tests/engine/fs.rs",
            "docs/dev/js-modules.md",
            "docs/dev/sandbox.md",
        ],
        "groups": [
            {"id": "runtime-modules", "name": "Runtime module definitions and registries", "paths": [
                "crates/nsh-core/src/runtime/",
                "crates/nsh-core/src/runtime_data.rs",
            ]},
            {"id": "i18n", "name": "Translations and time zones", "paths": [
                "crates/nsh-core/src/i18n.rs",
                "crates/nsh-i18n/src/",
            ]},
        ],
    },
    {
        "id": "compiler-bindings",
        "name": "Compiler, JSX lowering, macros and generated bindings",
        "unit": "E",
        "priority": 2,
        "summary": "Bundler, macros, UI-set descriptions, declarations, host prop/op specs and bindgen.",
        "depends_on": ["core-values", "core-styles", "core-renderer", "core-media", "core-elements"],
        "test_commands": ["cargo test -p nsh-bundler -p nsh-macros"],
        "fixtures": [
            "crates/nsh-macros/tests/macros/",
            "crates/nsh-bundler/src/standard_tests.rs",
            "crates/nsh-bundler/examples/browser_bootstrap.rs",
            "crates/nsh-js/tests/standard/",
            "tests/compat/cases/",
            "docs/dev/native-pipeline.md",
            "docs/dev/components.md",
            "docs/dev/rust-classes.md",
        ],
        "groups": [
            {"id": "bundler", "name": "Bundler, JSX compiler, imports, themes and hot updates", "paths": [
                "crates/nsh-bundler/",
            ]},
            {"id": "macros", "name": "Proc macros: components, props, events, modules, classes and host props", "paths": [
                "crates/nsh-macros/",
            ]},
            {"id": "spec-tables", "name": "Core JS spec tables and UI-set descriptions", "paths": [
                "crates/nsh-core/src/js/",
                "crates/nsh-core/src/element/description.rs",
            ]},
            {"id": "declarations", "name": "TypeScript declarations and surface comparison", "paths": [
                "crates/nsh-js/src/declarations.rs",
                "crates/nsh-js/src/surface.rs",
                "crates/nsh-js/src/standard/declarations.rs",
            ]},
            {"id": "bindgen", "name": "wasm-bindgen integration for web runtimes", "paths": [
                "crates/nsh-cli/src/bindgen.rs",
                "crates/nsh-cli/src/bindgen/",
            ]},
        ],
    },
    {
        "id": "js-runtime",
        "name": "JS VM runtime, native modules, web APIs and standard modules",
        "unit": "G",
        "priority": 2,
        "summary": "nsh-js: QuickJS host, JSX runtime, reactive bridge, modules, web APIs, standard library and sandbox.",
        "depends_on": ["core-values", "core-reactivity", "core-elements", "core-services", "compiler-bindings", "core-runtime"],
        "test_commands": ["cargo test -p nsh-js --all-features"],
        "fixtures": [
            "crates/nsh-js/tests/standard/",
            "crates/nsh-js/tests/web.rs",
            "crates/nsh-js/src/standard/url/file_path/tests.rs",
            "tests/compat/cases/",
            "docs/dev/js-modules.md",
            "docs/dev/sandbox.md",
            "docs/dev/rust-classes.md",
        ],
        "groups": [
            {"id": "vm-core", "name": "QuickJS host, bytecode, modules, protocol and DOM JSX runtime", "paths": [
                "crates/nsh-js/src/lib.rs",
                "crates/nsh-js/src/bytecode.rs",
                "crates/nsh-js/src/chunks.rs",
                "crates/nsh-js/src/classes.rs",
                "crates/nsh-js/src/clock.rs",
                "crates/nsh-js/src/components.rs",
                "crates/nsh-js/src/console.rs",
                "crates/nsh-js/src/coverage.rs",
                "crates/nsh-js/src/dom.rs",
                "crates/nsh-js/src/env.rs",
                "crates/nsh-js/src/error.rs",
                "crates/nsh-js/src/extensions.rs",
                "crates/nsh-js/src/host.rs",
                "crates/nsh-js/src/host_channel.rs",
                "crates/nsh-js/src/hot.rs",
                "crates/nsh-js/src/i18n.rs",
                "crates/nsh-js/src/keymap.rs",
                "crates/nsh-js/src/modules.rs",
                "crates/nsh-js/src/net.rs",
                "crates/nsh-js/src/platform_modules.rs",
                "crates/nsh-js/src/protocol.rs",
                "crates/nsh-js/src/reactive.rs",
                "crates/nsh-js/src/rejections.rs",
                "crates/nsh-js/src/resource.rs",
                "crates/nsh-js/src/sandbox.rs",
                "crates/nsh-js/src/state.rs",
                "crates/nsh-js/src/timers.rs",
                "crates/nsh-js/src/touch.rs",
                "crates/nsh-js/src/window.rs",
                "crates/nsh-js/src/desktop.rs",
                "crates/nsh-js/src/animated.rs",
                "crates/nsh-js/src/canvas.rs",
                "crates/nsh-js/src/canvas/",
                "crates/nsh-js/src/list.rs",
                "crates/nsh-js/src/navigation.rs",
                "crates/nsh-js/src/web_evaluation.rs",
                "crates/nsh-js/src/web_page.rs",
            ]},
            {"id": "standard", "name": "Standard module VM side (buffer, crypto, path, url, zlib, console, process, WebSocket)", "paths": [
                "re:crates/nsh-js/src/standard/(?!declarations\\.rs$).*\\.rs",
            ]},
            {"id": "web", "name": "Web APIs implemented for TS apps", "paths": [
                "crates/nsh-js/src/web/",
            ]},
            {"id": "tests", "name": "JS standard and web tests", "paths": [
                "crates/nsh-js/tests/",
            ]},
        ],
    },
    {
        "id": "engine-runtime",
        "name": "Engine thread, mount batches, shaders and GPU runtime",
        "unit": "G",
        "priority": 2,
        "summary": "nsh-engine and nsh-gpu: drives JS+core, mounts one batch per frame, shader/GPU views, storage and updates.",
        "depends_on": ["js-runtime", "core-renderer", "core-media", "core-services", "core-runtime", "packages-updates"],
        "test_commands": ["cargo test -p nsh-engine", "cargo test -p nsh-engine --features shader"],
        "fixtures": [
            "crates/nsh-engine/tests/engine/",
            "crates/nsh-gpu/",
            "crates/nsh-engine/src/shader.rs",
            "crates/nsh-engine/src/gpu.rs",
            "tests/compat/examples/counter.txt",
            "docs/dev/architecture.md",
            "docs/dev/native-pipeline.md",
            "docs/dev/shaders.md",
            "docs/dev/gpu-views.md",
        ],
        "groups": [
            {"id": "engine-core", "name": "Engine loop, frames, storage, host profile and errors", "paths": [
                "crates/nsh-engine/src/lib.rs",
                "crates/nsh-engine/src/access.rs",
                "crates/nsh-engine/src/app_directory.rs",
                "crates/nsh-engine/src/browser.rs",
                "crates/nsh-engine/src/cache.rs",
                "crates/nsh-engine/src/error.rs",
                "crates/nsh-engine/src/frames.rs",
                "crates/nsh-engine/src/host_channel.rs",
                "crates/nsh-engine/src/host_profile.rs",
                "crates/nsh-engine/src/local_storage.rs",
                "crates/nsh-engine/src/logging.rs",
                "crates/nsh-engine/src/net.rs",
                "crates/nsh-engine/src/perf.rs",
                "crates/nsh-engine/src/script.rs",
                "crates/nsh-engine/src/storage.rs",
                "crates/nsh-engine/src/symbolicate.rs",
                "crates/nsh-engine/src/updates.rs",
                "crates/nsh-engine/src/vulkan_guard.rs",
            ]},
            {"id": "shader-gpu", "name": "Shader renderer, GPU view surfaces and GPU app API", "paths": [
                "crates/nsh-engine/src/gpu.rs",
                "crates/nsh-engine/src/gpu_off.rs",
                "crates/nsh-engine/src/shader.rs",
                "crates/nsh-engine/src/shader_frame.rs",
                "crates/nsh-engine/src/shader_off.rs",
                "crates/nsh-engine/src/shader_surfaces.rs",
                "crates/nsh-engine/src/shader_surfaces_windows.rs",
                "crates/nsh-gpu/",
            ]},
            {"id": "tests", "name": "Engine integration and benchmark tests", "paths": [
                "crates/nsh-engine/tests/",
            ]},
        ],
    },
    {
        "id": "packages-updates",
        "name": "Signed packages, trust store and self-updates",
        "unit": "F",
        "priority": 2,
        "summary": "nsh-package and nsh-updater: signatures, certificates, revocation, manifests, deltas and install.",
        "depends_on": [],
        "test_commands": ["cargo test -p nsh-package -p nsh-updater"],
        "fixtures": [
            "crates/nsh-package/tests/trust.rs",
            "crates/nsh-core/src/runtime/updater/",
            "docs/dev/signed-packages.md",
            "docs/dev/updater.md",
        ],
        "groups": [
            {"id": "package-trust", "name": "Package format, keys, trust store and hosts", "paths": [
                "crates/nsh-package/",
            ]},
            {"id": "updater", "name": "Update manifests, deltas, installs and APK support", "paths": [
                "crates/nsh-updater/",
            ]},
        ],
    },
    {
        "id": "base-controls",
        "name": "Base controls: buttons, forms, menus, pickers, overlays and navigation",
        "unit": "H",
        "priority": 3,
        "summary": "Unstyled shared controls and interaction primitives in nsh-base.",
        "depends_on": ["core-values", "core-reactivity", "core-styles", "core-renderer", "core-elements", "core-services"],
        "test_commands": ["cargo test -p nsh-base"],
        "fixtures": [
            "crates/nsh-base/tests/base/",
            "tests/compat/cases/base/",
            "examples/gallery/",
            "docs/dev/components.md",
            "docs/dev/elements.md",
        ],
        "groups": [
            {"id": "controls", "name": "Controls, forms, menus, pickers, popups and small layout helpers", "paths": [
                "re:crates/nsh-base/src/(?!autoscroll\\.rs$|avatar\\.rs$|carousel\\.rs$|accordion\\.rs$|collapsible\\.rs$|link_hint\\.rs$|navigation\\.rs$|scrollbar\\.rs$|split_view\\.rs$|status_line\\.rs$|title_bar\\.rs$|theme\\.rs$|window\\.rs$|lib\\.rs$|updater_prompt\\.rs$|fold\\.rs$|sink_text\\.rs$|syntax\\.rs$|mdast_parse\\.rs$|mdast_tree\\.rs$|data_table/|plot/|emoji_picker/|term/|terminal\\.rs$|command\\.rs$|tree\\.rs$|table\\.rs$|editor/|rich_editor/|text_view/|diff/|dock/|resizable/|toast/).*\\.rs",
                "crates/nsh-base/src/avatar.rs",
                "crates/nsh-base/src/carousel.rs",
                "crates/nsh-base/src/accordion.rs",
                "crates/nsh-base/src/collapsible.rs",
            ]},
            {"id": "tests", "name": "Control, overlay, form and navigation tests", "paths": [
                "re:crates/nsh-base/tests/base/(?!dock\\.rs$|resizable\\.rs$|split_view\\.rs$|scrollbar\\.rs$|title_bar\\.rs$|toast\\.rs$|smooth_wheel\\.rs$|data_table.*\\.rs$|plot.*\\.rs$|emoji_picker\\.rs$|command\\.rs$|terminal\\.rs$|term\\.rs$|term_.*\\.rs$|tree\\.rs$|editor.*\\.rs$|rich_editor/|diff.*\\.rs$|text_view.*\\.rs$).*\\.rs",
            ]},
        ],
    },
    {
        "id": "base-workspace-layout",
        "name": "Base workspace, dock, resizable, navigation, chrome and theming",
        "unit": "H",
        "priority": 4,
        "summary": "App shell pieces: DockArea, ResizablePanelGroup, SplitView, navigation, title/status bars, toasts and theme.",
        "depends_on": ["core-values", "core-styles", "core-renderer", "core-animation", "base-controls"],
        "test_commands": ["cargo test -p nsh-base"],
        "fixtures": [
            "crates/nsh-base/tests/base/dock.rs",
            "crates/nsh-base/tests/base/resizable.rs",
            "crates/nsh-base/tests/base/split_view.rs",
            "crates/nsh-base/tests/base/scrollbar.rs",
            "crates/nsh-base/tests/base/title_bar.rs",
            "crates/nsh-base/tests/base/toast.rs",
            "docs/dev/dock.md",
        ],
        "groups": [
            {"id": "foundation", "name": "Base crate root, theme, navigation and chrome helpers", "paths": [
                "crates/nsh-base/src/lib.rs",
                "crates/nsh-base/src/theme.rs",
                "crates/nsh-base/src/navigation.rs",
                "crates/nsh-base/src/title_bar.rs",
                "crates/nsh-base/src/status_line.rs",
                "crates/nsh-base/src/link_hint.rs",
                "crates/nsh-base/src/updater_prompt.rs",
                "crates/nsh-base/src/autoscroll.rs",
                "crates/nsh-base/src/scrollbar.rs",
                "crates/nsh-base/src/window.rs",
            ]},
            {"id": "dock", "name": "DockArea, tab groups, splits, edge docks and drag/drop", "paths": [
                "crates/nsh-base/src/dock/",
            ]},
            {"id": "resizable-split", "name": "Resizable panels and SplitView", "paths": [
                "crates/nsh-base/src/resizable/",
                "crates/nsh-base/src/split_view.rs",
            ]},
            {"id": "toast", "name": "Toast infrastructure", "paths": [
                "crates/nsh-base/src/toast/",
            ]},
            {"id": "tests", "name": "Workspace layout tests", "paths": [
                "crates/nsh-base/tests/base/dock.rs",
                "crates/nsh-base/tests/base/resizable.rs",
                "crates/nsh-base/tests/base/split_view.rs",
                "crates/nsh-base/tests/base/scrollbar.rs",
                "crates/nsh-base/tests/base/title_bar.rs",
                "crates/nsh-base/tests/base/toast.rs",
                "crates/nsh-base/tests/base/smooth_wheel.rs",
            ]},
        ],
    },
    {
        "id": "base-data-views",
        "name": "Base data views: DataTable, plots, tree, command palette, emoji and terminal",
        "unit": "H",
        "priority": 4,
        "summary": "Virtualized data displays, charts and terminal emulator.",
        "depends_on": ["core-values", "core-renderer", "core-animation", "base-controls"],
        "test_commands": ["cargo test -p nsh-base --features plot,term"],
        "fixtures": [
            "crates/nsh-base/tests/base/data_table*.rs",
            "crates/nsh-base/tests/base/plot*.rs",
            "crates/nsh-base/tests/base/emoji_picker.rs",
            "crates/nsh-base/tests/base/command.rs",
            "crates/nsh-base/tests/base/terminal.rs",
            "crates/nsh-base/tests/base/term_*.rs",
            "crates/nsh-base/tests/base/tree.rs",
            "docs/dev/data-table.md",
        ],
        "groups": [
            {"id": "data-table", "name": "DataTable axes, columns, controller, selection and parts", "paths": [
                "crates/nsh-base/src/data_table/",
            ]},
            {"id": "plot", "name": "Plot, charts, treemap and sankey", "paths": [
                "crates/nsh-base/src/plot/",
            ]},
            {"id": "pickers-lists", "name": "Command palette, tree and table", "paths": [
                "crates/nsh-base/src/command.rs",
                "crates/nsh-base/src/tree.rs",
                "crates/nsh-base/src/table.rs",
            ]},
            {"id": "emoji", "name": "Emoji picker and data", "paths": [
                "crates/nsh-base/src/emoji_picker/",
            ]},
            {"id": "terminal", "name": "Terminal emulator and view", "paths": [
                "crates/nsh-base/src/term/",
                "crates/nsh-base/src/terminal.rs",
            ]},
            {"id": "tests", "name": "Data view tests", "paths": [
                "crates/nsh-base/tests/base/data_table.rs",
                "crates/nsh-base/tests/base/data_table_keyboard.rs",
                "crates/nsh-base/tests/base/plot.rs",
                "crates/nsh-base/tests/base/plot_moves.rs",
                "crates/nsh-base/tests/base/emoji_picker.rs",
                "crates/nsh-base/tests/base/command.rs",
                "crates/nsh-base/tests/base/terminal.rs",
                "crates/nsh-base/tests/base/term.rs",
                "crates/nsh-base/tests/base/term_cells.rs",
                "crates/nsh-base/tests/base/term_input.rs",
                "crates/nsh-base/tests/base/term_mouse.rs",
                "crates/nsh-base/tests/base/term_updates.rs",
                "crates/nsh-base/tests/base/tree.rs",
            ]},
        ],
    },
    {
        "id": "base-editor",
        "name": "Base code Editor and shared text-editing helpers",
        "unit": "H",
        "priority": 4,
        "summary": "Code editor model, display rows, carets, syntax highlighting, search, diagnostics and input sink.",
        "depends_on": ["core-values", "core-reactivity", "core-renderer", "core-elements", "base-controls"],
        "test_commands": ["cargo test -p nsh-base --features editor,highlight"],
        "fixtures": [
            "crates/nsh-base/tests/base/editor*.rs",
            "crates/nsh-base/src/editor/",
            "docs/dev/editor.md",
        ],
        "groups": [
            {"id": "editor", "name": "Editor model, display, commands, language support and parts", "paths": [
                "crates/nsh-base/src/editor/",
            ]},
            {"id": "shared-text", "name": "Shared syntax, folding and input sink", "paths": [
                "crates/nsh-base/src/syntax.rs",
                "crates/nsh-base/src/fold.rs",
                "crates/nsh-base/src/sink_text.rs",
            ]},
            {"id": "tests", "name": "Editor tests", "paths": [
                "crates/nsh-base/tests/base/editor.rs",
                "crates/nsh-base/tests/base/editor_completion.rs",
                "crates/nsh-base/tests/base/editor_definition.rs",
                "crates/nsh-base/tests/base/editor_diagnostics.rs",
                "crates/nsh-base/tests/base/editor_languages.rs",
            ]},
        ],
    },
    {
        "id": "base-rich-editor",
        "name": "Base RichEditor headless kernel and view",
        "unit": "H",
        "priority": 4,
        "summary": "ProseMirror-style schema, transactions, commands, extensions, tables, formats, JS face and view.",
        "depends_on": ["core-values", "core-reactivity", "core-renderer", "core-elements", "base-controls"],
        "test_commands": ["cargo test -p nsh-base --features rich-editor"],
        "fixtures": [
            "crates/nsh-base/tests/base/rich_editor/",
            "crates/nsh-base/src/rich_editor/",
            "docs/dev/rich-editor.md",
        ],
        "groups": [
            {"id": "model-transform", "name": "Schema, model, details, transforms and tests", "paths": [
                "crates/nsh-base/src/rich_editor/mod.rs",
                "crates/nsh-base/src/rich_editor/model/",
                "crates/nsh-base/src/rich_editor/transform/",
                "crates/nsh-base/src/rich_editor/details.rs",
            ]},
            {"id": "state", "name": "Editor state and commands", "paths": [
                "crates/nsh-base/src/rich_editor/state/",
                "crates/nsh-base/src/rich_editor/commands/",
            ]},
            {"id": "extensions", "name": "Extensions, tables, formats and JS", "paths": [
                "crates/nsh-base/src/rich_editor/extensions/",
                "crates/nsh-base/src/rich_editor/tables/",
                "crates/nsh-base/src/rich_editor/formats/",
                "crates/nsh-base/src/rich_editor/js/",
            ]},
            {"id": "view", "name": "RichEditor native view", "paths": [
                "crates/nsh-base/src/rich_editor/view/",
            ]},
            {"id": "tests", "name": "RichEditor tests", "paths": [
                "crates/nsh-base/tests/base/rich_editor/",
            ]},
        ],
    },
    {
        "id": "base-text-diff",
        "name": "Base TextView, DiffView and Markdown helpers",
        "unit": "H",
        "priority": 4,
        "summary": "Document views for Markdown/HTML, diffs and shared Markdown tree handling.",
        "depends_on": ["core-values", "core-renderer", "base-controls", "base-editor"],
        "test_commands": ["cargo test -p nsh-base"],
        "fixtures": [
            "crates/nsh-base/tests/base/text_view*.rs",
            "crates/nsh-base/tests/base/diff*.rs",
            "crates/nsh-base/src/text_view/",
            "crates/nsh-base/src/diff/",
            "docs/dev/text-view.md",
            "docs/dev/diff.md",
        ],
        "groups": [
            {"id": "text-view", "name": "TextView, Markdown/HTML, math, search, selection and parts", "paths": [
                "crates/nsh-base/src/text_view/",
            ]},
            {"id": "diff", "name": "Diff model, files, geometry, highlighting and controller", "paths": [
                "crates/nsh-base/src/diff/",
            ]},
            {"id": "markdown", "name": "Shared Markdown tree parsing", "paths": [
                "crates/nsh-base/src/mdast_parse.rs",
                "crates/nsh-base/src/mdast_tree.rs",
            ]},
            {"id": "tests", "name": "TextView and diff tests", "paths": [
                "crates/nsh-base/tests/base/text_view.rs",
                "crates/nsh-base/tests/base/text_view_search.rs",
                "crates/nsh-base/tests/base/diff.rs",
                "crates/nsh-base/tests/base/diff_decorations.rs",
                "crates/nsh-base/tests/base/diff_highlight.rs",
                "crates/nsh-base/tests/base/diff_reveal.rs",
                "crates/nsh-base/tests/base/diff_visible_range.rs",
            ]},
        ],
    },
    {
        "id": "platform-capabilities",
        "name": "Official nsh-extra capability modules",
        "unit": "I",
        "priority": 5,
        "summary": "nsh-extra platform modules: camera, location, photos, push, share and speech, with tests.",
        "depends_on": ["core-elements", "core-services", "engine-runtime", "platform-linux", "platform-macos", "platform-apple", "platform-windows", "platform-android", "platform-web"],
        "test_commands": [
            "cargo test -p nsh-extra --features camera,location,photos,push,share,speech",
            "cargo clippy -p nsh-extra --target wasm32-unknown-unknown --features nsh-extra/location,nsh-extra/share,nsh-extra/speech",
        ],
        "fixtures": [
            "crates/nsh-extra/tests/extra/",
            "crates/nsh-extra/src/*/tests.rs",
            "examples/extra/",
            "docs/dev/features.md",
            "docs/dev/extensions.md",
        ],
        "groups": [
            {"id": "camera-photos", "name": "Camera and photos", "paths": [
                "crates/nsh-extra/src/camera/",
                "crates/nsh-extra/src/photos/",
            ]},
            {"id": "location-push", "name": "Location and push notifications", "paths": [
                "crates/nsh-extra/src/location/",
                "crates/nsh-extra/src/push/",
            ]},
            {"id": "share-speech", "name": "Share sheet and speech recognition", "paths": [
                "crates/nsh-extra/src/share/",
                "crates/nsh-extra/src/speech/",
            ]},
            {"id": "platform-shared", "name": "Shared extra module plumbing and tests", "paths": [
                "crates/nsh-extra/src/lib.rs",
                "crates/nsh-extra/src/android.rs",
                "crates/nsh-extra/tests/",
            ]},
        ],
    },
    {
        "id": "platform-linux",
        "name": "Linux GTK backend, development host and release runner",
        "unit": "I",
        "priority": 4,
        "summary": "GTK 4 platform, Pango text, input, scroll, navigation, native components, host and runner.",
        "depends_on": ["core-renderer", "core-elements", "core-services", "engine-runtime", "base-controls", "base-data-views", "base-editor", "base-rich-editor", "base-text-diff"],
        "test_commands": [
            "cargo test -p nsh-platform-linux -p nsh-linux-host -p nsh-linux-app",
            "cargo clippy -p nsh-platform-linux -p nsh-linux-host -p nsh-linux-app --all-targets",
            "./target/debug/nsh test examples/gallery --target linux --headless",
        ],
        "fixtures": [
            "crates/nsh-platform-linux/",
            "crates/nsh-linux-host/",
            "crates/nsh-linux-app/",
            "tests/compat/examples/gallery.txt",
            "tests/compat/examples/desktop.txt",
            "docs/dev/linux.md",
        ],
        "groups": [
            {"id": "platform", "name": "GTK platform backend", "paths": [
                "crates/nsh-platform-linux/",
            ]},
            {"id": "host-app", "name": "Linux development host and release runner", "paths": [
                "crates/nsh-linux-host/",
                "crates/nsh-linux-app/",
            ]},
        ],
    },
    {
        "id": "platform-macos",
        "name": "macOS AppKit backend, development host and release runner",
        "unit": "I",
        "priority": 4,
        "summary": "AppKit views, Core Text, input/scroll/navigation, windows, native components, host and runner.",
        "depends_on": ["core-renderer", "core-elements", "core-services", "engine-runtime", "base-controls", "base-data-views", "base-editor", "base-rich-editor", "base-text-diff", "platform-apple"],
        "test_commands": [
            "cargo test -p nsh-platform-macos -p nsh-macos-host -p nsh-macos-app",
            "cargo clippy -p nsh-platform-macos -p nsh-macos-host -p nsh-macos-app -p nsh-extra --all-targets --features nsh-platform-macos/dev,nsh-extra/location,nsh-extra/share,nsh-extra/speech",
            "./target/debug/nsh test examples/gallery --target macos --headless",
        ],
        "fixtures": [
            "crates/nsh-platform-macos/tests/native/",
            "crates/nsh-platform-macos/tests/accessibility/",
            "crates/nsh-platform-macos/tests/*.rs",
            "crates/nsh-macos-host/",
            "crates/nsh-macos-app/",
            "docs/dev/macos.md",
        ],
        "groups": [
            {"id": "platform", "name": "AppKit platform backend", "paths": [
                "crates/nsh-platform-macos/src/",
            ]},
            {"id": "tests", "name": "macOS native and accessibility tests", "paths": [
                "crates/nsh-platform-macos/tests/",
            ]},
            {"id": "host-app", "name": "macOS development host and release runner", "paths": [
                "crates/nsh-macos-host/",
                "crates/nsh-macos-app/",
            ]},
        ],
    },
    {
        "id": "platform-apple",
        "name": "Shared Apple layer and iOS UIKit backend, host and release runner",
        "unit": "I",
        "priority": 5,
        "summary": "Apple shared services, UIKit backend, Catalyst/iOS development host and release runner.",
        "depends_on": ["core-renderer", "core-elements", "core-services", "engine-runtime", "base-controls", "base-data-views", "base-editor", "base-rich-editor", "base-text-diff"],
        "test_commands": [
            "cargo clippy -p nsh-platform-ios -p nsh-ios-host -p nsh-ios-app -p nsh-extra --target aarch64-apple-ios-macabi --features nsh-platform-ios/embed,nsh-platform-ios/dev,nsh-extra/camera,nsh-extra/photos,nsh-extra/location,nsh-extra/push,nsh-extra/share,nsh-extra/speech",
            "./target/debug/nsh test examples/gallery --target ios",
        ],
        "fixtures": [
            "crates/nsh-platform-apple/",
            "crates/nsh-platform-ios/",
            "crates/nsh-ios-host/",
            "crates/nsh-ios-app/",
            "examples/embed-ios/",
            "examples/embed-android/",
            "docs/dev/embedding.md",
        ],
        "groups": [
            {"id": "apple-shared", "name": "Shared Apple services, CoreText, accessibility and web helpers", "paths": [
                "crates/nsh-platform-apple/",
            ]},
            {"id": "ios-platform", "name": "UIKit backend", "paths": [
                "crates/nsh-platform-ios/",
            ]},
            {"id": "ios-host-app", "name": "iOS development host and release runner", "paths": [
                "crates/nsh-ios-host/",
                "crates/nsh-ios-app/",
            ]},
        ],
    },
    {
        "id": "platform-windows",
        "name": "Windows Win32 backend, development host and release runner",
        "unit": "I",
        "priority": 5,
        "summary": "Win32 views, Direct2D/DirectWrite, input/IME, WebView2, styling, packaging helpers, host and runner.",
        "depends_on": ["core-renderer", "core-elements", "core-services", "engine-runtime", "base-controls", "base-data-views", "base-editor", "base-rich-editor", "base-text-diff"],
        "test_commands": [
            "cargo test -p nsh-platform-windows -p nsh-windows-host -p nsh-windows-app",
            "cargo clippy -p nsh-platform-windows -p nsh-windows-host -p nsh-windows-app -p nsh-extra --all-targets --features nsh-extra/location,nsh-extra/share,nsh-extra/speech",
        ],
        "fixtures": [
            "crates/nsh-platform-windows/src/render/tests/",
            "crates/nsh-platform-windows/src/access/uia/text/geometry_tests.rs",
            "crates/nsh-platform-windows/examples/transparent.rs",
            "crates/nsh-windows-host/",
            "crates/nsh-windows-app/",
            "docs/dev/windows.md",
        ],
        "groups": [
            {"id": "platform", "name": "Win32 platform backend", "paths": [
                "crates/nsh-platform-windows/",
            ]},
            {"id": "host-app", "name": "Windows development host and release runner", "paths": [
                "crates/nsh-windows-host/",
                "crates/nsh-windows-app/",
            ]},
        ],
    },
    {
        "id": "platform-android",
        "name": "Android native-view backend",
        "unit": "I",
        "priority": 5,
        "summary": "Android platform crate: UI-thread mount, JNI maps, text, input, images, networking and dev agent.",
        "depends_on": ["core-renderer", "core-elements", "core-services", "engine-runtime", "base-controls", "base-data-views", "base-editor", "base-rich-editor", "base-text-diff"],
        "test_commands": [
            "cargo xtask android",
            "cargo xtask clippy-android",
            "./target/debug/nsh test examples/gallery --target android",
        ],
        "fixtures": [
            "crates/nsh-platform-android/tests/app-view/",
            "crates/nsh-platform-android/tests/image-budget/",
            "tests/compat/cases/android/",
            "docs/dev/embedding.md",
        ],
        "groups": [
            {"id": "platform", "name": "Android platform backend", "paths": [
                "crates/nsh-platform-android/",
            ]},
        ],
    },
    {
        "id": "platform-web",
        "name": "Web runtime, browser backend, DOM bridge and text engine",
        "unit": "I",
        "priority": 5,
        "summary": "WebAssembly runtime, browser JS engine bridge, DOM encoding, text layout and web-only features.",
        "depends_on": ["core-renderer", "core-elements", "core-services", "core-media", "engine-runtime", "base-controls", "base-data-views", "base-editor", "base-rich-editor", "base-text-diff", "compiler-bindings"],
        "test_commands": [
            "cargo test -p nsh-platform-web",
            "cargo clippy -p nsh-platform-web --target wasm32-unknown-unknown --features compiler",
            "./target/debug/nsh test examples/gallery --target web",
        ],
        "fixtures": [
            "crates/nsh-platform-web/tests/text/",
            "crates/nsh-platform-web/tests/text_engine/",
            "tests/web/",
            "docs/dev/web.md",
        ],
        "groups": [
            {"id": "runtime", "name": "Web runtime, encoding, canvas, text and shader", "paths": [
                "crates/nsh-platform-web/build.rs",
                "crates/nsh-platform-web/src/lib.rs",
                "crates/nsh-platform-web/src/animation.rs",
                "crates/nsh-platform-web/src/app_sets.rs",
                "crates/nsh-platform-web/src/canvas.rs",
                "crates/nsh-platform-web/src/encode.rs",
                "crates/nsh-platform-web/src/encode/",
                "crates/nsh-platform-web/src/event.rs",
                "crates/nsh-platform-web/src/ffi.rs",
                "crates/nsh-platform-web/src/filesystem.rs",
                "crates/nsh-platform-web/src/gpu.rs",
                "crates/nsh-platform-web/src/net.rs",
                "crates/nsh-platform-web/src/random.rs",
                "crates/nsh-platform-web/src/shader.rs",
                "crates/nsh-platform-web/src/storage.rs",
                "crates/nsh-platform-web/src/test_log.rs",
                "crates/nsh-platform-web/src/text.rs",
                "crates/nsh-platform-web/src/text/",
                "crates/nsh-platform-web/src/websocket.rs",
            ]},
            {"id": "browser", "name": "Browser JS engine, DOM bridge, streams and classes", "paths": [
                "crates/nsh-platform-web/src/browser/",
            ]},
            {"id": "tests", "name": "Web text engine tests", "paths": [
                "crates/nsh-platform-web/tests/",
            ]},
        ],
    },
    {
        "id": "platform-tui",
        "name": "Terminal TUI backend and host",
        "unit": "I",
        "priority": 5,
        "summary": "Ratatui/crossterm platform, cell rendering, input, menus, palette, terminal host and tests.",
        "depends_on": ["core-renderer", "core-elements", "core-services", "engine-runtime", "base-controls", "base-data-views", "base-editor", "base-text-diff", "base-workspace-layout"],
        "test_commands": [
            "cargo test -p nsh-platform-tui -p nsh-tui-host",
            "cargo clippy -p nsh-platform-tui -p nsh-tui-host --all-targets",
        ],
        "fixtures": [
            "crates/nsh-platform-tui/tests/tui/",
            "crates/nsh-tui-host/tests/",
            "docs/dev/tui.md",
        ],
        "groups": [
            {"id": "platform", "name": "TUI platform backend and tests", "paths": [
                "crates/nsh-platform-tui/",
            ]},
            {"id": "host", "name": "TUI host app and tests", "paths": [
                "crates/nsh-tui-host/",
            ]},
        ],
    },
    {
        "id": "platform-gpui",
        "name": "GPUI embedding backend and host",
        "unit": "I",
        "priority": 6,
        "summary": "Separate GPUI workspace: embedding backend, surface drawing, text, input, chrome, host and render test.",
        "depends_on": ["core-renderer", "core-elements", "core-services", "engine-runtime", "base-controls", "platform-apple"],
        "test_commands": [
            "cargo test --manifest-path crates/gpui/Cargo.toml",
            "cargo clippy --manifest-path crates/gpui/Cargo.toml --all-targets --features nsh-platform-gpui/dev",
        ],
        "fixtures": [
            "crates/gpui/nsh-platform-gpui/tests/render/main.rs",
            "crates/gpui/nsh-platform-gpui/src/tests.rs",
            "examples/embed-gpui/",
            "docs/dev/gpui.md",
            "docs/dev/embedding.md",
        ],
        "groups": [
            {"id": "platform", "name": "GPUI platform backend", "paths": [
                "crates/gpui/nsh-platform-gpui/",
            ]},
            {"id": "host", "name": "GPUI development host", "paths": [
                "crates/gpui/nsh-gpui-host/",
            ]},
        ],
    },
    {
        "id": "toolchain-cli",
        "name": "CLI toolchain: commands, Rust apps, nshm, packaging and signing",
        "unit": "J",
        "priority": 4,
        "summary": "nsh-cli: init/build/run/test/dev/check/compat, generated Rust workspaces, nshm, package, publish, sign, upgrade.",
        "depends_on": ["compiler-bindings", "js-runtime", "engine-runtime", "packages-updates", "test-harness", "dev-server", "base-controls", "base-data-views", "base-editor", "base-rich-editor", "platform-linux", "platform-macos", "platform-apple", "platform-windows", "platform-android", "platform-web", "platform-tui", "platform-gpui"],
        "test_commands": [
            "cargo test -p nsh-cli",
            "cargo build -p nsh-cli",
            "./target/debug/nsh check examples/hopper",
            "./target/debug/nsh test examples/counter --trace",
        ],
        "fixtures": [
            "crates/nsh-cli/tests/cli/",
            "crates/nsh-cli/src/rust_app/",
            "cases in tests/compat/",
            "docs/dev/tooling.md",
            "docs/dev/signed-packages.md",
            "docs/dev/commands.md",
        ],
        "groups": [
            {"id": "app-commands", "name": "Entry point, init/build/run/check/compat/extension commands", "paths": [
                "crates/nsh-cli/build.rs",
                "crates/nsh-cli/src/main.rs",
                "crates/nsh-cli/src/build.rs",
                "crates/nsh-cli/src/run.rs",
                "crates/nsh-cli/src/dev.rs",
                "crates/nsh-cli/src/dev_port.rs",
                "crates/nsh-cli/src/entry.rs",
                "crates/nsh-cli/src/init.rs",
                "crates/nsh-cli/src/check.rs",
                "crates/nsh-cli/src/component.rs",
                "crates/nsh-cli/src/compat.rs",
                "crates/nsh-cli/src/extension.rs",
                "crates/nsh-cli/src/requires.rs",
                "crates/nsh-cli/src/native_features.rs",
                "crates/nsh-cli/src/nsh_lock.rs",
                "crates/nsh-cli/src/temp.rs",
                "crates/nsh-cli/src/ui.rs",
                "crates/nsh-cli/src/logger.rs",
                "crates/nsh-cli/src/headless.rs",
                "crates/nsh-cli/src/platforms.rs",
            ]},
            {"id": "rust-app-nshm", "name": "Generated Rust app workspaces, templates and nshm resolution", "paths": [
                "crates/nsh-cli/src/rust_app/",
                "crates/nsh-cli/src/templates/",
                "crates/nsh-cli/src/nshm/",
                "crates/nsh-cli/src/nshm_api.rs",
            ]},
            {"id": "test-runners", "name": "nsh test command, reporters, changed/coverage and target drivers", "paths": [
                "crates/nsh-cli/src/test.rs",
                "crates/nsh-cli/src/test/",
                "crates/nsh-cli/src/test_android.rs",
                "crates/nsh-cli/src/test_attach.rs",
                "crates/nsh-cli/src/test_host.rs",
                "crates/nsh-cli/src/test_ios.rs",
                "crates/nsh-cli/src/test_web.rs",
                "crates/nsh-cli/src/cdp.rs",
                "crates/nsh-cli/src/ios_device.rs",
            ]},
            {"id": "packaging-platforms", "name": "Package assembly for native, Android, Apple, Windows, Linux and web targets", "paths": [
                "crates/nsh-cli/src/package.rs",
                "crates/nsh-cli/src/android.rs",
                "crates/nsh-cli/src/android/",
                "crates/nsh-cli/src/apple.rs",
                "crates/nsh-cli/src/windows.rs",
                "crates/nsh-cli/src/linux_pkg.rs",
                "crates/nsh-cli/src/linux_store.rs",
                "crates/nsh-cli/src/msix.rs",
                "crates/nsh-cli/src/xar.rs",
                "crates/nsh-cli/src/elf.rs",
                "crates/nsh-cli/src/icon_resize.rs",
                "crates/nsh-cli/src/provisioning.rs",
                "crates/nsh-cli/src/app_assets.rs",
                "crates/nsh-cli/src/app_extensions.rs",
                "crates/nsh-cli/src/module_meta.rs",
                "crates/nsh-cli/src/runtime.rs",
                "crates/nsh-cli/src/runner_link.rs",
                "crates/nsh-cli/src/web.rs",
                "crates/nsh-cli/src/web/",
            ]},
            {"id": "publish-upgrade", "name": "Signing, store publishing, self-update and updater settings", "paths": [
                "crates/nsh-cli/src/sign.rs",
                "crates/nsh-cli/src/store.rs",
                "crates/nsh-cli/src/play.rs",
                "crates/nsh-cli/src/publish_ios.rs",
                "crates/nsh-cli/src/publish_windows.rs",
                "crates/nsh-cli/src/self_update.rs",
                "crates/nsh-cli/src/updater.rs",
            ]},
            {"id": "tests", "name": "CLI command-line tests", "paths": [
                "crates/nsh-cli/tests/",
            ]},
        ],
    },
    {
        "id": "dev-server",
        "name": "Development server protocol, server and client",
        "unit": "J",
        "priority": 4,
        "summary": "nsh-dev: dev session protocol, HTTP/websocket server, client attach, logging and range requests.",
        "depends_on": ["core-values", "engine-runtime", "js-runtime", "compiler-bindings"],
        "test_commands": ["cargo test -p nsh-dev --all-features"],
        "fixtures": [
            "crates/nsh-dev/tests/roundtrip.rs",
            "crates/nsh-dev/src/tests/protocol_drag.rs",
            "docs/dev/tooling.md",
        ],
        "groups": [
            {"id": "dev-server", "name": "Dev server, client and protocol", "paths": [
                "crates/nsh-dev/",
            ]},
        ],
    },
    {
        "id": "xtask-maintenance",
        "name": "Packaging, distribution, compatibility and web maintainer tasks",
        "unit": "J/K",
        "priority": 5,
        "summary": "xtask: Android/iOS embedding artifacts, distribution, website/web runtime, emoji data and compat recording.",
        "depends_on": ["toolchain-cli", "packages-updates", "platform-android", "platform-apple", "platform-web", "platform-gpui", "test-harness"],
        "test_commands": [
            "cargo test -p xtask",
            "cargo xtask compat",
            "cargo xtask web",
            "cargo xtask dist",
        ],
        "fixtures": [
            "crates/xtask/src/",
            "docs/dev/commands.md",
            "docs/dev/tooling.md",
            ".github/workflows/",
        ],
        "groups": [
            {"id": "tasks", "name": "Maintainer tasks", "paths": [
                "crates/xtask/",
            ]},
        ],
    },
]

TEST_PATH_RE = re.compile(
    r"(?:^|/)tests(?:/|$)|(?:^|/)tests\.rs$|_tests\.rs$"
)
EXTRA_TEST_FILES = {
    "crates/nsh-base/src/rich_editor/model/test_schema.rs",
}


def git(args: list[str], check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=check,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def load_tree(commit: str) -> dict[str, int]:
    """Return repository-relative .rs paths -> line count at commit."""
    result = git(["ls-tree", "-r", "--full-tree", commit])
    oids: list[tuple[str, str]] = []
    for line in result.stdout.decode("utf-8").splitlines():
        meta, path = line.split("\t", 1)
        _mode, kind, oid = meta.split()
        if kind == "blob" and path.endswith(".rs"):
            oids.append((oid, path))
    if not oids:
        raise RuntimeError(f"no .rs files found at {commit}")
    # Count lines with one cat-file --batch process. communicate() drains
    # stdout while stdin is written, avoiding a pipe-buffer deadlock.
    request = "".join(oid + "\n" for oid, _path in oids).encode("ascii")
    proc = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=ROOT,
        input=request,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        raise RuntimeError(f"git cat-file --batch failed: {err}")
    stream = proc.stdout
    counts: dict[str, int] = {}
    offset = 0
    for _oid, path in oids:
        newline = stream.index(b"\n", offset)
        header = stream[offset:newline].decode("ascii")
        offset = newline + 1
        parts = header.split()
        if len(parts) < 3 or parts[1] != "blob":
            raise RuntimeError(f"unexpected git cat-file header: {header!r}")
        size = int(parts[2])
        content = stream[offset : offset + size]
        offset += size + 1  # skip trailing newline
        counts[path] = content.count(b"\n")
    return counts


def matches(pattern: str, path: str) -> bool:
    if pattern.startswith("re:"):
        return re.fullmatch(pattern[3:], path) is not None
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if "*" in pattern or "?" in pattern:
        return fnmatch.fnmatchcase(path, pattern)
    return path == pattern


def role_of(path: str) -> str:
    if path in GENERATED_FILES:
        return "generated"
    if path.startswith("examples/") or "/examples/" in path:
        return "example"
    if path.startswith("tests/"):
        return "fixture"
    if path == "build.rs" or path.endswith("/build.rs"):
        return "build"
    if TEST_PATH_RE.search(path) or path in EXTRA_TEST_FILES:
        return "test"
    return "runtime"


def inventory(commit: str) -> dict:
    counts = load_tree(commit)
    owners: dict[str, list[tuple[str, str]]] = {}
    omitted: list[str] = []
    overlaps: dict[str, list[str]] = {}
    for path in sorted(counts):
        hits = []
        for area in AREAS:
            for group in area["groups"]:
                for pattern in group["paths"]:
                    if matches(pattern, path):
                        hits.append((area["id"], group["id"]))
        if not hits:
            omitted.append(path)
        elif len(hits) > 1:
            overlaps[path] = [f"{a}/{g}" for a, g in hits]
        else:
            owners[path] = hits
    if omitted or overlaps:
        lines = []
        if omitted:
            lines.append(f"Omitted files ({len(omitted)}):")
            lines.extend(f"  {p}" for p in omitted[:80])
            if len(omitted) > 80:
                lines.append(f"  ... and {len(omitted) - 80} more")
        if overlaps:
            lines.append(f"Overlapping files ({len(overlaps)}):")
            for p, hits in list(overlaps.items())[:80]:
                lines.append(f"  {p}: {', '.join(hits)}")
            if len(overlaps) > 80:
                lines.append(f"  ... and {len(overlaps) - 80} more")
        raise ValueError("\n".join(lines))

    by_area: dict[str, dict] = {}
    for area in AREAS:
        files = [p for p, hit in owners.items() if hit[0][0] == area["id"]]
        group_data = []
        for group in area["groups"]:
            gfiles = [
                p
                for p in files
                if any(
                    matches(pattern, p)
                    for g in area["groups"]
                    if g["id"] == group["id"]
                    for pattern in g["paths"]
                )
            ]
            role_counts = Counter(role_of(p) for p in gfiles)
            group_data.append(
                {
                    "id": group["id"],
                    "name": group["name"],
                    "patterns": group["paths"],
                    "files": len(gfiles),
                    "lines": sum(counts[p] for p in gfiles),
                    "roles": dict(sorted(role_counts.items())),
                }
            )
        role_counts = Counter(role_of(p) for p in files)
        by_area[area["id"]] = {
            "id": area["id"],
            "name": area["name"],
            "unit": area["unit"],
            "priority": area["priority"],
            "summary": area["summary"],
            "depends_on": area["depends_on"],
            "test_commands": area["test_commands"],
            "fixtures": area["fixtures"],
            "files": len(files),
            "lines": sum(counts[p] for p in files),
            "roles": dict(sorted(role_counts.items())),
            "groups": group_data,
            "paths": sorted(files),
        }

    return {
        "commit": commit,
        "total_files": len(counts),
        "total_lines": sum(counts.values()),
        "omitted": omitted,
        "overlaps": overlaps,
        "manual_progress": MANUAL_PROGRESS,
        "areas": by_area,
        "all_files": counts,
    }


def filtered_json(data: dict, area_id: str | None, include_files: bool) -> dict:
    areas = data["areas"]
    if area_id is not None:
        if area_id not in areas:
            raise SystemExit(f"unknown area: {area_id}")
        selected = [areas[area_id]]
    else:
        selected = [areas[a["id"]] for a in AREAS]
    out_areas = []
    for area in selected:
        item = {k: v for k, v in area.items() if k != "paths"}
        if include_files:
            item["files"] = [
                {"path": p, "lines": data["all_files"][p], "role": role_of(p)}
                for p in area["paths"]
            ]
        out_areas.append(item)
    return {
        "commit": data["commit"],
        "total_files": data["total_files"],
        "total_lines": data["total_lines"],
        "area_order": [a["id"] for a in AREAS],
        "validation": {
            "omitted": len(data["omitted"]),
            "overlaps": len(data["overlaps"]),
        },
        "manual_progress": data["manual_progress"],
        "areas": out_areas,
    }


def render_markdown(data: dict) -> str:
    areas = data["areas"]
    lines: list[str] = []
    lines.append("# Rewrite coverage inventory")
    lines.append("")
    lines.append(
        "Generated by `python3 blood/coverage.py --check --write-markdown` at "
        f"Rust commit `{data['commit']}`. Do not edit the generated inventory by hand; "
        "update `MANUAL_PROGRESS` in `blood/coverage.py` for progress."
    )
    lines.append("")
    lines.append(
        f"**Scope:** {data['total_files']} tracked `.rs` files, "
        f"{data['total_lines']:,} lines, across the root Cargo workspace and the "
        "separate `crates/gpui` workspace. Each file belongs to exactly one "
        "testable migration area; tests, examples, generated files, fixtures, "
        "build scripts and runtime are counted separately."
    )
    lines.append("")
    lines.append(
        f"**Validation:** omitted = {len(data['omitted'])}, overlaps = "
        f"{len(data['overlaps'])}. This check is deliberately structural: it does "
        "not infer completion from translated `.blood` files."
    )
    lines.append("")
    lines.append("## Hand-maintained progress")
    lines.append("")
    lines.append(
        "Completion is recorded manually only after an exit check passes; file or "
        "translation counts are not evidence of completion."
    )
    lines.append("")
    lines.append("| Work | Area | Status | Evidence / note |")
    lines.append("| --- | --- | --- | --- |")
    for item in data["manual_progress"]:
        area = item["area"] or "—"
        note = item["note"].replace("|", "\\|")
        lines.append(f"| {item['id']} | `{area}` | {item['status']} | {note} |")
    lines.append("")
    lines.append("## Highest-priority ports beyond the counter")
    lines.append("")
    lines.append(
        "The counter proves only the standalone Blood UI path. The next ports, in "
        "dependency order, are:"
    )
    lines.append("")
    lines.append(
        "1. **A — Reference fixtures** (`fixtures-compat`, `test-harness`): capture "
        "event-by-event state and traces for desktop, gallery and hopper, after "
        "counter; `tests/compat/examples/*.txt` are the checked-in references."
    )
    lines.append(
        "2. **B/C — Core values and reactivity** (`core-values`, `core-reactivity`): "
        "finish geometry, color, transforms, text indices, keyed lists, IDs and the "
        "reactive graph against Rust unit suites."
    )
    lines.append(
        "3. **D — Renderer foundation** (`core-renderer`, `core-styles`, "
        "`core-elements`, `core-animation`, `core-media`): shadow tree, style/Tailwind "
        "resolution, flex/grid layout, text measurement and mount batches, replayable "
        "through both headless hosts."
    )
    lines.append(
        "4. **E — Compiler and bindings** (`compiler-bindings`): JSX lowering, "
        "declarations, host props, events, native registrations and encoded ops from "
        "one spec; compare generated artifacts and bundler fixtures."
    )
    lines.append(
        "5. **G — Runtime** (`js-runtime`, `engine-runtime`, `core-runtime`): QuickJS "
        "native and browser engine on web, module registry, globals, `nsh:rt`, quotas, "
        "permissions and event ordering with unchanged TSX."
    )
    lines.append(
        "6. **I — Linux host path** (`platform-linux`): replace the experimental GPU "
        "adapter with the Linux native view adapter for the counter/reference input "
        "script and compare screenshots and frame timings."
    )
    lines.append("")
    lines.append("## Area summary")
    lines.append("")
    lines.append(
        "| Area | Unit | Pri | Files | Lines | Roles | Depends on | Test commands | "
        "Reference fixtures / docs |"
    )
    lines.append("| --- | --- | ---: | ---: | ---: | --- | --- | --- | --- |")
    for area in (areas[a["id"]] for a in AREAS):
        roles = ", ".join(f"{k} {v}" for k, v in area["roles"].items())
        deps = ", ".join(f"`{d}`" for d in area["depends_on"]) or "none"
        cmds = "<br>".join(f"`{c}`" for c in area["test_commands"])
        fixtures = ", ".join(f"`{f}`" for f in area["fixtures"])
        lines.append(
            f"| `{area['id']}` — {area['name']} | {area['unit']} | "
            f"{area['priority']} | {area['files']} | {area['lines']:,} | {roles} | "
            f"{deps} | {cmds} | {fixtures} |"
        )
    lines.append("")
    lines.append("## Area and module breakdown")
    lines.append("")
    for area in (areas[a["id"]] for a in AREAS):
        lines.append(f"### `{area['id']}` — {area['name']}")
        lines.append("")
        lines.append(area["summary"])
        lines.append("")
        if len(area["groups"]) > 1:
            lines.append("| Module group | Files | Lines | Roles |")
            lines.append("| --- | ---: | ---: | --- |")
            for group in area["groups"]:
                roles = ", ".join(f"{k} {v}" for k, v in group["roles"].items())
                lines.append(
                    f"| {group['name']} (`{group['id']}`) | {group['files']} | "
                    f"{group['lines']:,} | {roles} |"
                )
            lines.append("")
        else:
            roles = ", ".join(f"{k} {v}" for k, v in area["roles"].items())
            lines.append(f"{area['files']} files, {area['lines']:,} lines ({roles}).")
            lines.append("")
        lines.append(f"- **Depends on:** {', '.join(f'`{d}`' for d in area['depends_on']) or 'none'}")
        lines.append(
            "- **Test commands:** "
            + "; ".join(f"`{c}`" for c in area["test_commands"])
        )
        lines.append(
            "- **Reference fixtures / docs:** "
            + ", ".join(f"`{f}`" for f in area["fixtures"])
        )
        lines.append("")
    lines.append("## Script usage")
    lines.append("")
    lines.append("```sh")
    lines.append("python3 blood/coverage.py --check")
    lines.append("python3 blood/coverage.py --json --area core-renderer")
    lines.append("python3 blood/coverage.py --paths --area core-renderer")
    lines.append("python3 blood/coverage.py --check --write-markdown")
    lines.append("```")
    lines.append("")
    lines.append(
        "`--json` emits compact machine-readable area/group records (patterns, "
        "counts, roles, dependencies, commands); add `--files` for the explicit "
        "path list of one or all areas. `--paths --area <id>` prints one path per "
        "line for orchestration filters."
    )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", default=PINNED_COMMIT, help="git commit to inventory")
    parser.add_argument("--check", action="store_true", help="validate complete, disjoint assignment")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument("--files", action="store_true", help="include explicit files in --json or paths")
    parser.add_argument("--paths", action="store_true", help="print repo-relative paths")
    parser.add_argument("--area", help="limit output to one area id")
    parser.add_argument("--markdown", action="store_true", help="emit markdown to stdout")
    parser.add_argument(
        "--write-markdown",
        action="store_true",
        help=f"write generated markdown to {OUTPUT.name}",
    )
    args = parser.parse_args()

    try:
        git(["cat-file", "-e", f"{args.commit}^{{commit}}"])
        data = inventory(args.commit)
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"coverage.py: {error}", file=sys.stderr)
        return 1

    if args.area and args.area not in data["areas"]:
        print(f"coverage.py: unknown area {args.area!r}", file=sys.stderr)
        return 2
    selected_ids = [args.area] if args.area else [a["id"] for a in AREAS]

    if args.paths:
        for area_id in selected_ids:
            for path in data["areas"][area_id]["paths"]:
                print(path)
        return 0

    if args.json:
        mode = args.files
        print(json.dumps(filtered_json(data, args.area, mode), indent=2, ensure_ascii=False))
        return 0

    markdown = render_markdown(data)
    if args.write_markdown:
        OUTPUT.write_text(markdown, encoding="utf-8")
    if args.markdown:
        print(markdown)
    elif not args.write_markdown or args.check:
        # Concise default summary, optionally filtered.
        print(
            f"{data['total_files']} Rust files, {data['total_lines']:,} lines; "
            f"omitted={len(data['omitted'])}, overlaps={len(data['overlaps'])}"
        )
        print(f"{'area':24} {'unit':5} {'pri':>3} {'files':>6} {'lines':>8}  roles")
        for area_id in selected_ids:
            area = data["areas"][area_id]
            roles = ",".join(f"{k}:{v}" for k, v in area["roles"].items())
            print(
                f"{area['id']:24} {area['unit']:5} {area['priority']:>3} "
                f"{area['files']:>6} {area['lines']:>8,}  {roles}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
