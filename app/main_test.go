package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func get(t *testing.T, path string) *httptest.ResponseRecorder {
	t.Helper()
	rec := httptest.NewRecorder()
	newHandler().ServeHTTP(rec, httptest.NewRequest(http.MethodGet, path, nil))
	return rec
}

func TestHealthOK(t *testing.T) {
	if got := get(t, "/health").Code; got != http.StatusOK {
		t.Fatalf("GET /health = %d, want %d", got, http.StatusOK)
	}
}

func TestHealthFailsWhenBuiltUnhealthy(t *testing.T) {
	old := healthy
	healthy = "false"
	t.Cleanup(func() { healthy = old })

	if got := get(t, "/health").Code; got != http.StatusServiceUnavailable {
		t.Fatalf("GET /health = %d, want %d", got, http.StatusServiceUnavailable)
	}
}

func TestRoot(t *testing.T) {
	rec := get(t, "/")
	if rec.Code != http.StatusOK {
		t.Fatalf("GET / = %d, want %d", rec.Code, http.StatusOK)
	}
	if ct := rec.Header().Get("Content-Type"); ct != "application/json" {
		t.Fatalf("Content-Type = %q, want application/json", ct)
	}
}

func TestUnknownPathIs404(t *testing.T) {
	if got := get(t, "/nope").Code; got != http.StatusNotFound {
		t.Fatalf("GET /nope = %d, want %d", got, http.StatusNotFound)
	}
}
