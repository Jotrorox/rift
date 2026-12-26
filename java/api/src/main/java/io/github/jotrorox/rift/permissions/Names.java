package io.github.jotrorox.rift.permissions;

import java.nio.charset.StandardCharsets;

/** Validation shared by the value classes; the rules match the Gyr store. */
final class Names {
    static final int MAX_NODE = 256;
    static final int MAX_NAME = 64;
    static final int MAX_LABEL = 96;

    private Names() {}

    /** Lowercase ASCII letters only, as the proxy does. */
    static String asciiLower(String text) {
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            if (c >= 'A' && c <= 'Z') {
                char[] chars = text.toCharArray();
                for (int j = i; j < chars.length; j++) {
                    if (chars[j] >= 'A' && chars[j] <= 'Z') {
                        chars[j] = (char) (chars[j] + ('a' - 'A'));
                    }
                }
                return new String(chars);
            }
        }
        return text;
    }

    static int utf8Length(String text) {
        return text.getBytes(StandardCharsets.UTF_8).length;
    }

    static boolean hasControl(String text) {
        return text.codePoints().anyMatch(Character::isISOControl);
    }

    private static boolean nodeChar(char c) {
        return (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == ':' || c == '-';
    }

    /** Whether {@code node} is a normalised permission pattern. */
    static boolean validNode(String node) {
        if (node.equals("*")) {
            return true;
        }
        if (node.length() > MAX_NODE) {
            return false;
        }
        String body = node.endsWith(".*") ? node.substring(0, node.length() - 2) : node;
        int start = 0;
        while (true) {
            int end = body.indexOf('.', start);
            int stop = end < 0 ? body.length() : end;
            if (stop == start) {
                return false;
            }
            for (int i = start; i < stop; i++) {
                if (!nodeChar(body.charAt(i))) {
                    return false;
                }
            }
            if (end < 0) {
                return true;
            }
            start = end + 1;
        }
    }

    static String name(String field, String name) {
        String lower = asciiLower(name);
        boolean valid = !lower.isEmpty() && lower.length() <= MAX_NAME
                && lower.chars().allMatch(c -> (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9')
                        || c == '_' || c == '.' || c == '-');
        if (!valid) {
            throw invalid(field, name, "use 1 to 64 bytes of [a-z0-9_.-]");
        }
        return lower;
    }

    static IllegalArgumentException invalid(String field, String value, String reason) {
        String quoted = value.length() > MAX_LABEL ? value.substring(0, MAX_LABEL) : value;
        return new IllegalArgumentException("invalid " + field + " \"" + quoted + "\": " + reason);
    }

    /** Order by code point, which is the byte order of UTF-8 used by Rift. */
    static int compare(String a, String b) {
        int i = 0;
        int j = 0;
        while (i < a.length() && j < b.length()) {
            int x = a.codePointAt(i);
            int y = b.codePointAt(j);
            if (x != y) {
                return Integer.compare(x, y);
            }
            i += Character.charCount(x);
            j += Character.charCount(y);
        }
        return Integer.compare(a.length() - i, b.length() - j);
    }
}
