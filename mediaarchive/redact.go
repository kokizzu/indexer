package mediaarchive

import (
	"regexp"
	"strings"
)

var (
	secretAssignmentRE = regexp.MustCompile(`(?i)("?(?:api[_ -]?key|password|passwd|secret|access[_ -]?token|refresh[_ -]?token|token)"?\s*[:=]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;]+)`)
	authorizationRE    = regexp.MustCompile(`(?i)(authorization\s*:\s*)(?:bearer|basic)\s+[^\s,;]+`)
	qbtTokenRE         = regexp.MustCompile(`qbt_[A-Za-z0-9_-]{24,}`)
)

func redactSensitiveText(input string) (string, int) {
	count := 0
	input = authorizationRE.ReplaceAllStringFunc(input, func(value string) string {
		count++
		return authorizationRE.ReplaceAllString(value, `${1}[REDACTED]`)
	})
	input = secretAssignmentRE.ReplaceAllStringFunc(input, func(value string) string {
		count++
		parts := secretAssignmentRE.FindStringSubmatch(value)
		if len(parts) < 2 {
			return "[REDACTED]"
		}
		return parts[1] + `"[REDACTED]"`
	})
	input = qbtTokenRE.ReplaceAllStringFunc(input, func(string) string {
		count++
		return "[REDACTED]"
	})

	lines := strings.SplitAfter(input, "\n")
	if len(lines) < 2 {
		return input, count
	}
	header := strings.TrimSuffix(strings.TrimSuffix(lines[0], "\n"), "\r")
	columns := strings.Split(header, "\t")
	secretColumns := make([]int, 0)
	for i, name := range columns {
		name = strings.Trim(strings.ToLower(strings.TrimSpace(name)), `"'`)
		name = strings.ReplaceAll(name, "-", "_")
		if name == "api_key" || name == "apikey" || name == "password" || name == "passwd" ||
			name == "secret" || name == "token" || name == "access_token" ||
			name == "refresh_token" || name == "authorization" || name == "private_key" {
			secretColumns = append(secretColumns, i)
		}
	}
	if len(secretColumns) == 0 {
		return input, count
	}
	for i := 1; i < len(lines); i++ {
		line := lines[i]
		if line == "" {
			continue
		}
		ending := ""
		if strings.HasSuffix(line, "\n") {
			ending = "\n"
			line = strings.TrimSuffix(line, "\n")
		}
		if strings.HasSuffix(line, "\r") {
			ending = "\r" + ending
			line = strings.TrimSuffix(line, "\r")
		}
		fields := strings.Split(line, "\t")
		for _, column := range secretColumns {
			if column >= len(fields) || fields[column] == "" || fields[column] == "[REDACTED]" {
				continue
			}
			fields[column] = "[REDACTED]"
			count++
		}
		lines[i] = strings.Join(fields, "\t") + ending
	}
	return strings.Join(lines, ""), count
}
