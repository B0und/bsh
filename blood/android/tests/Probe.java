package com.longbridge.nsh;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.util.Arrays;
import static com.longbridge.nsh.Ids.*;

/** JVM contract test. Real Android classes compile separately against android.jar. */
public final class Probe {
    public static void main(String[] args) throws Exception {
        ByteBuffer b = ByteBuffer.wrap(System.in.readAllBytes()).order(ByteOrder.LITTLE_ENDIAN);
        byte[] ops = new byte[b.getInt()];
        b.get(ops);
        byte[] layouts = new byte[b.remaining()];
        b.get(layouts);
        NshView view = new NshView();
        BloodMount.submit(view, ops, layouts, 2.625f, 42);
        for (byte[] bad : new byte[][] {
                Arrays.copyOf(layouts, layouts.length + 1), new byte[]{-1, -1, -1, -1}
        }) {
            try {
                BloodMount.submit(view, ops, bad, 2.625f, 43);
                throw new AssertionError("accepted malformed layouts");
            } catch (IllegalArgumentException expected) {}
        }
        assert view.calls == 1;
    }
}

final class TextLayouts {
    static final int ALIGN_AUTO = 0;
    static Object prepare(String text, int[] ints, float[] floats, String[] strings, int align,
                          int maxLines, int ellipsize, float density, float indent, int shadow,
                          float dx, float dy, float radius, float[] attachments, String family,
                          int weight, boolean italic, float size, float lineHeight) {
        assert text.equals("+1") && density == 2.625f && size == 18 && weight == 700;
        assert Arrays.equals(ints, new int[] {0, 2, 700, 0, -1, -1, -1, -1, 0, 0, 0, -1});
        assert Arrays.equals(floats, new float[] {18, 0, 0, 0, Float.NaN, 0, 0, 0, 0});
        return text;
    }

    static Object layout(Object prepared, float width, float height) {
        assert width > 0 && height > 0;
        return new float[] {width, height};
    }
}

final class NshView {
    int calls;

    private static void words(ByteBuffer b, int... values) {
        for (int value : values) {
            int actual = b.getInt();
            if (actual != value) throw new AssertionError("byte " + (b.position() - 4)
                    + " expected " + value + " got " + actual);
        }
    }

    void submit(byte[] ops, Object[] objects, long seq) {
        ++calls;
        assert seq == 42 && objects.length == 1;
        float[] label = (float[]) objects[0];
        ByteBuffer b = ByteBuffer.wrap(ops).order(ByteOrder.LITTLE_ENDIAN);
        words(b, CREATE, 2, KIND_VIEW, CREATE, 3, KIND_TEXT,
                INSERT, 2, 3, NO_SIBLING, INSERT, 1, 2, NO_SIBLING);
        words(b, VIEW_STYLE, 2, 0xff1f883d);
        for (int i = 0; i < 4; ++i) assert b.getFloat() == 12;
        words(b, 0, 0, 0, 0, 0, 0xff000000, 0xff000000, 0xff000000, 0xff000000, BORDER_SOLID);
        int one = Float.floatToIntBits(1), half = Float.floatToIntBits(.5f);
        words(b, one, 0, 0, 0, one, one, 0, 0, 0, 0, 0, 0, 0, 0, FRACTION, half, FRACTION, half);
        words(b, new int[2 + 4 + 2 * 27]); // clip, shadows and gradients, two empty filters
        words(b, 0, 0, 0xff000000, BORDER_SOLID, 0, 0, 0);
        words(b, new int[8 + 9 + 4]); // transition, animation, glass
        words(b, EVENTS, 2, 1 << PRESS, 0, 0, 0);
        for (int id : new int[]{2, 3}) {
            words(b, FRAME, id);
            assert b.getFloat() == 0 && b.getFloat() == 0;
            float w = b.getFloat(), h = b.getFloat();
            assert w > 0 && h > 0;
            if (id == 3) assert w == label[0] && h == label[1];
        }
        words(b, TEXT, 3, 0, 0, 0);
        assert b.getFloat() == label[0] && b.getFloat() == label[1];
        words(b, 0, SELECTABLE_UNSET, 0, 0, 1, -1, 0);
        assert !b.hasRemaining();
    }
}
