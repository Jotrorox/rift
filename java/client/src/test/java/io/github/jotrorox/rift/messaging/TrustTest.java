package io.github.jotrorox.rift.messaging;

import static org.junit.jupiter.api.Assertions.assertDoesNotThrow;
import static org.junit.jupiter.api.Assertions.assertThrows;

import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.security.cert.CertificateException;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.List;
import org.junit.jupiter.api.Test;

class TrustTest {
    private static final String AUTHORITY = """
            -----BEGIN CERTIFICATE-----
            MIIBdDCCARqgAwIBAgIUVVuJwHYHQjIpxXrNdYX7oK9eQo8wCgYIKoZIzj0EAwIw
            FzEVMBMGA1UEAwwMUmlmdCB0ZXN0IENBMCAXDTI2MTIyOTAyMTQwOFoYDzIxMjYx
            MjA1MDIxNDA4WjAXMRUwEwYDVQQDDAxSaWZ0IHRlc3QgQ0EwWTATBgcqhkjOPQIB
            BggqhkjOPQMBBwNCAASxBxY8EA8ZRifWcy7y6on4kWB0Z7YmUPYMqZCUEZsbwkZm
            O0l8m79Fo6B207VsC/7cXP5XJqLV0iBDoPlFj/B+o0IwQDAdBgNVHQ4EFgQUB8ur
            WqkdrNj/Em2A5Zg50oBSLS4wDwYDVR0TAQH/BAUwAwEB/zAOBgNVHQ8BAf8EBAMC
            AQYwCgYIKoZIzj0EAwIDSAAwRQIgLyxiCjzbBXeOmSeH864ziF8j8FOfwc0YIHtx
            dIJ64S8CIQDYiVBxof0DM3tfjlOcDjvPzg1j4z6gjwSAZ4i7ZL1ZFQ==
            -----END CERTIFICATE-----
            """;
    /** A P-256 server certificate whose key may only sign, like the ones Rift issues. */
    private static final String SERVER = """
            -----BEGIN CERTIFICATE-----
            MIIBeTCCASCgAwIBAgIUKDToH1sQlYqHYTI73ayeuaSGg70wCgYIKoZIzj0EAwIw
            FzEVMBMGA1UEAwwMUmlmdCB0ZXN0IENBMCAXDTI2MTIyOTAyMTQwOFoYDzIxMjYx
            MjA1MDIxNDA4WjAUMRIwEAYDVQQDDAlsb2NhbGhvc3QwWTATBgcqhkjOPQIBBggq
            hkjOPQMBBwNCAAQETfLlyQRIfAtGMiH6mhunOk1mKQqKblQzmVD8uiVaK2ajclHq
            BnSk2nGxAdVtq1Wn2rAjQuEsutRqUArS7pyco0swSTAMBgNVHRMBAf8EAjAAMA4G
            A1UdDwEB/wQEAwIHgDATBgNVHSUEDDAKBggrBgEFBQcDATAUBgNVHREEDTALggls
            b2NhbGhvc3QwCgYIKoZIzj0EAwIDRwAwRAIgT6oXPn92X/GiaYpd9FSFZ5EWw0HX
            yBUWi7N/N/Kynr8CIAMY4jdq5ERWn2uMed4AJVjz5n6q52xMStuW7LP0L6tl
            -----END CERTIFICATE-----
            """;

    @Test
    void acceptsSigningOnlyServerKeys() throws Exception {
        var trust = MessagingClient.Builder.trustManager(List.of(certificate(AUTHORITY)));
        // The type that kwik passes for every server.
        assertDoesNotThrow(() -> trust.checkServerTrusted(chain(), "RSA"));
    }

    @Test
    void rejectsServersOfAnotherAuthority() throws Exception {
        var trust = MessagingClient.Builder.trustManager(List.of(foreign()));
        assertThrows(CertificateException.class, () -> trust.checkServerTrusted(chain(), "RSA"));
    }

    private static X509Certificate[] chain() throws Exception {
        return new X509Certificate[] {certificate(SERVER)};
    }

    /** Any trusted root of this runtime. None of them issued the test certificate. */
    private static X509Certificate foreign() throws Exception {
        var factory = javax.net.ssl.TrustManagerFactory.getInstance("PKIX");
        factory.init((java.security.KeyStore) null);
        return ((javax.net.ssl.X509TrustManager) factory.getTrustManagers()[0]).getAcceptedIssuers()[0];
    }

    private static X509Certificate certificate(String pem) throws Exception {
        return (X509Certificate) CertificateFactory.getInstance("X.509")
                .generateCertificate(new ByteArrayInputStream(pem.getBytes(StandardCharsets.US_ASCII)));
    }
}
