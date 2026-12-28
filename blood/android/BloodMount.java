package com.longbridge.nsh;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;

/** Engine-thread entry point for one trusted bsh.android.Encoded batch. */
final class BloodMount {
    private BloodMount() {}

    static void submit(NshView view, byte[] ops, byte[] layouts, float density, long seq) {
        if (!(density > 0) || !Float.isFinite(density)) throw new IllegalArgumentException("density");
        ByteBuffer b = ByteBuffer.wrap(layouts).order(ByteOrder.LITTLE_ENDIAN);
        int count = b.hasRemaining() ? b.getInt() : 0;
        if (count < 0 || count > b.remaining() / 36) throw new IllegalArgumentException("layout count");
        Object[] objects = new Object[count];
        for (int i = 0; i < count; ++i) objects[i] = layout(b, density);
        if (b.hasRemaining()) throw new IllegalArgumentException("trailing layout bytes");
        view.submit(ops, objects, seq);
    }

    private static Object layout(ByteBuffer b, float density) {
        float width = b.getFloat(), height = b.getFloat();
        int length = b.getInt();
        if (length < 0 || length > b.remaining()) throw new IllegalArgumentException("label length");
        String text = new String(b.array(), b.position(), length, StandardCharsets.UTF_8);
        b.position(b.position() + length);
        int runs = b.getInt();
        if (runs < 1 || runs > b.remaining() / 20) throw new IllegalArgumentException("run count");
        int[] ints = new int[runs * BloodWire.SPAN_INTS];
        float[] floats = new float[runs * BloodWire.SPAN_FLOATS];
        int end = 0;
        for (int i = 0; i < runs; ++i) {
            int n = i * BloodWire.SPAN_INTS, f = i * BloodWire.SPAN_FLOATS;
            ints[n] = end;
            end = b.getInt();
            if (end < ints[n] || end > text.length()) throw new IllegalArgumentException("span end");
            ints[n + 1] = end;
            ints[n + 2] = b.getInt();
            ints[n + 3] = b.getInt() != 0 ? BloodWire.ITALIC : 0;
            ints[n + 4] = ints[n + 5] = b.getInt();
            ints[n + 6] = ints[n + 7] = ints[n + 11] = -1;
            floats[f] = b.getFloat();
            floats[f + 4] = Float.NaN;
        }
        if (end != text.length()) throw new IllegalArgumentException("incomplete spans");
        Object prepared = TextLayouts.prepare(text, ints, floats, new String[0], TextLayouts.ALIGN_AUTO,
                0, 0, density, 0, 0, 0, 0, 0, new float[0], null, ints[2], ints[3] != 0, floats[0], 0);
        return TextLayouts.layout(prepared, width, height);
    }
}
