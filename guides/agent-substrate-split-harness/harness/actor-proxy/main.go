// Command actor-proxy connects a Codex harness to one Agent Substrate actor.
//
// Codex reaches a remote exec-server through a plain WebSocket URL
// (environments.toml `url`). The Agent Substrate ingress router, however, only
// admits mTLS clients whose pod certificate carries an allowlisted SPIFFE ID, and
// selects the actor from the `ate-target-actor` request header. actor-proxy runs
// next to Codex in the harness pod, listens on loopback, and forwards every
// request -- including the WebSocket upgrade that carries the exec-server
// protocol -- to atenet-router over mTLS with the routing header set. It does not
// parse the exec-server protocol.
package main

import (
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"log"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"sync"
	"time"
)

func env(key, def string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return def
}

// certSource reloads the kubelet-managed credential bundle when it rotates.
// A podCertificate credential bundle holds the private key followed by the
// certificate chain in one PEM file.
type certSource struct {
	path    string
	mu      sync.Mutex
	modTime time.Time
	cert    *tls.Certificate
}

func (s *certSource) get(*tls.CertificateRequestInfo) (*tls.Certificate, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	fi, err := os.Stat(s.path)
	if err != nil {
		return nil, err
	}
	if s.cert != nil && fi.ModTime().Equal(s.modTime) {
		return s.cert, nil
	}
	pem, err := os.ReadFile(s.path)
	if err != nil {
		return nil, err
	}
	cert, err := tls.X509KeyPair(pem, pem)
	if err != nil {
		return nil, fmt.Errorf("parse %s: %w", s.path, err)
	}
	s.cert, s.modTime = &cert, fi.ModTime()
	return s.cert, nil
}

func main() {
	listen := env("LISTEN_ADDR", "127.0.0.1:8765")
	if len(os.Args) > 1 && os.Args[1] == "healthcheck" {
		// Used as the sidecar's exec startup probe: the proxy listens on
		// loopback only, which an httpGet probe cannot reach.
		resp, err := http.Get("http://" + listen + "/healthz")
		if err != nil || resp.StatusCode != http.StatusOK {
			os.Exit(1)
		}
		return
	}
	routerAddr := env("ROUTER_ADDR", "atenet-router.ate-system.svc:443")
	serverName := env("ROUTER_SERVER_NAME", "atenet-router.ate-system.svc")
	bundle := env("CREDENTIAL_BUNDLE", "/run/router-client/credential-bundle.pem")
	caFile := env("ROUTER_CA", "/run/router-client/router-ca.pem")
	target := os.Getenv("TARGET_ACTOR") // <atespace>/<actor>
	if target == "" {
		log.Fatal("TARGET_ACTOR (<atespace>/<actor>) is required")
	}

	caPEM, err := os.ReadFile(caFile)
	if err != nil {
		log.Fatalf("read router CA: %v", err)
	}
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(caPEM) {
		log.Fatalf("no certificates in %s", caFile)
	}
	certs := &certSource{path: bundle}

	upstream := &url.URL{Scheme: "https", Host: routerAddr}
	proxy := &httputil.ReverseProxy{
		Rewrite: func(r *httputil.ProxyRequest) {
			r.SetURL(upstream)
			// Keep the application authority; the router selects the actor
			// from ate-target-actor, never from Host.
			r.Out.Host = r.In.Host
			r.Out.Header.Set("ate-target-actor", target)
		},
		Transport: &http.Transport{
			// HTTP/1.1 so the WebSocket upgrade passes through unchanged.
			ForceAttemptHTTP2: false,
			TLSClientConfig: &tls.Config{
				ServerName:           serverName,
				RootCAs:              roots,
				GetClientCertificate: certs.get,
				MinVersion:           tls.VersionTLS12,
			},
			// The router parks a request while it resumes a suspended actor
			// (60 s by default), so allow a generous response-header wait.
			ResponseHeaderTimeout: 90 * time.Second,
			IdleConnTimeout:       90 * time.Second,
		},
		ErrorLog: log.Default(),
	}

	mux := http.NewServeMux()
	mux.HandleFunc("/healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.Handle("/", proxy)
	log.Printf("actor-proxy: %s -> https://%s (ate-target-actor=%s)", listen, routerAddr, target)
	log.Fatal(http.ListenAndServe(listen, mux))
}
