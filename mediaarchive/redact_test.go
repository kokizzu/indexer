package mediaarchive

import (
	"strings"
	"testing"
)

func TestRedactSensitiveValuesInLogsAndStructuredText(t *testing.T) {
	input := "Authorization: Bearer bearer-secret\n" +
		"{\"api_key\":\"json-secret\",\"ok\":true}\n" +
		"password=plain-secret\n" +
		"qbt_0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMN\n"

	got, count := redactSensitiveText(input)
	for _, secret := range []string{"bearer-secret", "json-secret", "plain-secret", "qbt_0123456789"} {
		if strings.Contains(got, secret) {
			t.Fatalf("redacted output still contains credential-shaped value %q", secret)
		}
	}
	if count != 4 {
		t.Fatalf("expected four redactions, got %d: %q", count, got)
	}
	if !strings.Contains(got, `"ok":true`) {
		t.Fatalf("redaction damaged unrelated JSON fields: %q", got)
	}
}

func TestRedactSensitiveTSVColumnsWithoutChangingShape(t *testing.T) {
	input := "title\tapi_key\tstatus\nfilm\tprivate-key\tok\n"
	got, count := redactSensitiveText(input)
	if count != 1 {
		t.Fatalf("expected one TSV-column redaction, got %d", count)
	}
	if got != "title\tapi_key\tstatus\nfilm\t[REDACTED]\tok\n" {
		t.Fatalf("unexpected TSV redaction: %q", got)
	}
}
