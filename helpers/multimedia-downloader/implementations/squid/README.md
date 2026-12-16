# Squid Proxy: Multimedia Cache

[Squid](https://www.squid-cache.org/)  is a powerful, open-source caching proxy for HTTP, HTTPS, and FTP traffic, engineered to accelerate content delivery and minimize bandwidth consumption.

Key Capabilities:

📊 Intelligent Eviction - Advanced algorithms ensure optimal use of available cache space.

🚀 Bandwidth Reduction - Utilizes collapsed forwarding to cut origin server load.

💾 Versatile Storage - Supports memory-only, disk-based, or hybrid caching configurations.

📈 Massive Scalability - Maximize single-node hardware with concurrent SMP workers, or distribute load globally via cache hierarchies and external load balancing.

Deployment: Primarily operates as a forward proxy.


## 🚀 Automated Deployment and Testing

Execute the [deploy-and-test-squid.sh](test/deploy-and-test-squid.sh) script to run cache validations and inspect the resulting logs. Run it with `--help` for the full option list.

The script deploys into the current `kubectl` context and namespace. On exit it deletes everything it created unless `--skip-cleanup` is given, so pass that flag whenever the proxy should stay in use after the test. It does not create a namespace. Set the target namespace on the context before running; when the context has no namespace, `default` is used:

```bash
kubectl config set-context --current --namespace=<namespace>
```

`--platform` (default `k8s`) selects the overlay under `overlays/`. `--openshift` is an alias for `--platform openshift`, and `--context <ctx>` switches the kubectl context first. The commands below read the platform from a variable; set it once:

```bash
export PLATFORM=k8s   # or: openshift
```

Run the HTTP test and keep the proxy deployed:

```bash
./helpers/multimedia-downloader/implementations/squid/test/deploy-and-test-squid.sh --platform ${PLATFORM} --skip-cleanup
```

Drop `--skip-cleanup` to tear everything down at the end of the run.

### Understanding Log Results

- **TCP_HIT:** Served fast from disk cache.
- **TCP_MEM_HIT:** Served ultra-fast from memory cache.
- **TCP_MISS:** Downloaded from the origin server (not in cache).
- **TCP_TUNNEL:** Encrypted HTTPS traffic passed through blindly (not cached).

For more detailed explanations of log statuses and monitoring cache hit rates, see the [Squid monitoring guide](https://oneuptime.com/blog/post/2026-03-20-squid-monitor-cache-hit-rates-ipv4/view).

## 🔒 HTTPS Caching

By default, proxies cannot see inside encrypted HTTPS traffic. Here is how Squid manages encrypted flows depending on your configuration:

* **Blind Tunneling (CONNECT):** Passes encrypted TCP traffic through an opaque tunnel. 
    * *Trade-off:* Zero visibility; no caching or granular filtering is possible.
* **Full Decryption ([SSL Bump](https://wiki.squid-cache.org/Features/SslBump) MITM):** Intercepts, decrypts, and re-encrypts traffic using a custom Root CA. 
    * *Trade-off:* Enables full inspection and caching, but requires complex certificate management and raises privacy/legal risks.
* **Smart Inspection ([Peek & Splice](https://wiki.squid-cache.org/Features/SslPeekAndSplice)):** Inspects the unencrypted SNI (Server Name Indication) during the TLS handshake. 
    * *Trade-off:* Allows domain-based filtering without requiring full decryption.

> **Note:** While Squid supports TLS 1.3, new privacy standards like ECH (Encrypted Client Hello) and ESNI encrypt the destination domain itself. Since the proxy cannot see the target to apply policy, these connections must be spliced (passed through blindly) to prevent connection failure.

> **Warning:**  SSL Bump breaks end-to-end trust. Always ensure you have legal and compliance approval before intercepting HTTPS traffic.

### 🚀 Automated Deployment and Testing

The SSL Bump test needs the custom Squid image in a registry that your cluster can access.

**Step 1: set your target registry**

```bash
export SQUID_IMAGE_REGISTRY="image-registry"
```

**Step 2: build and push the image**

Run this step to build the image and push it to your registry. You only need to do this once, or whenever the image configuration changes. (Note: The --build-push flag automatically sets --mode ssl-bump).

```bash
./helpers/multimedia-downloader/implementations/squid/test/deploy-and-test-squid.sh --build-push
```

Make the pushed image accessible from your cluster, then proceed to step 3.

**Step 3: deploy and test**

This keeps the proxy, its CA secrets and the test client deployed so clients can be pointed at it; drop `--skip-cleanup` to tear everything down at the end of the run.

```bash
./helpers/multimedia-downloader/implementations/squid/test/deploy-and-test-squid.sh --mode ssl-bump --platform ${PLATFORM} --skip-cleanup
```

(Note: You can always pass --registry <url> manually if you prefer not to use the environment variable).

## 🛠️ Manual Deployment

> **Note:** The following steps assume your target cluster is already running and your active `kubectl` context is set correctly. They read the platform from a variable; set it once:

```bash
export PLATFORM=k8s   # or: openshift
```

### Standard HTTP Proxy

The deployment runs the `ubuntu/squid:6.6-24.04_beta` image. The `_beta` suffix is the Canonical release channel of the image, not a Squid pre-release, and the `6.6-24.04` track publishes no `_stable` or `_candidate` channel.

**Step 1: deploy**

```bash
kubectl apply -k helpers/multimedia-downloader/implementations/squid/http/overlays/${PLATFORM}
kubectl apply -f helpers/multimedia-downloader/service.yaml
kubectl rollout status deployment/multimedia-downloader --timeout=120s
```

**Step 2: verify**

Run the same request twice through the proxy, then read the cache status from the Squid log. Both requests return `200`; the log shows `TCP_MISS` for the first and `TCP_MEM_HIT` (or `TCP_HIT`) for the second:

```bash
kubectl run curl-test --image=curlimages/curl:8.11.1 --restart=Never -- sleep 60
kubectl wait --for=condition=Ready pod/curl-test --timeout=60s
kubectl exec curl-test -- curl -sf -x http://multimedia-downloader:80 -o /dev/null -w "%{http_code}\n" http://images.cocodataset.org/val2017/000000039769.jpg
kubectl exec curl-test -- curl -sf -x http://multimedia-downloader:80 -o /dev/null -w "%{http_code}\n" http://images.cocodataset.org/val2017/000000039769.jpg
kubectl logs -l app=multimedia-downloader -c squid --tail=5 | grep 000000039769.jpg
```

### SSL Bump Proxy (Advanced)

Because SSL Bump intercepts encrypted traffic, it requires a custom CA certificate and a custom container image. The overlays reference the image as the placeholder `REPLACE_SQUID_SSL_BUMP_IMAGE`, which you replace at deploy time.

**Step 1: generate the CA certificate**

Because the Squid deployment mounts the certificate secrets, they must exist in the cluster before the deployment process begins.

| Secret | Contents | Mounted by |
|--------|----------|------------|
| `squid-ssl-certs` | CA cert + private key | Squid proxy (signs intercepted TLS) |
| `squid-ca-public-cert` | CA cert only | Client pods (trust the proxy CA) |

To generate the secrets in the current context's namespace run:
```bash
./helpers/multimedia-downloader/implementations/squid/test/generate-ssl-certs.sh
```

The script writes the CA certificate and private key to `squid-ssl-certs/` in the working directory, which `.gitignore` excludes. `--out-dir <dir>` selects a different directory; `.gitignore` does not cover a custom directory, so keep its contents out of commits.

**Step 2: deploy**

First build the [Dockerfile](docker/Dockerfile.squid-ssl-bump) and push it to a registry that your cluster can access:

```bash
export SQUID_IMAGE_REGISTRY=<your-registry>
docker build -t ${SQUID_IMAGE_REGISTRY}/squid-ssl-bump:dev \
  -f helpers/multimedia-downloader/implementations/squid/docker/Dockerfile.squid-ssl-bump \
  helpers/multimedia-downloader/implementations/squid/docker/
docker push ${SQUID_IMAGE_REGISTRY}/squid-ssl-bump:dev
```

Next apply the overlay for your platform and point the deployment at the pushed image:

```bash
kubectl apply -k helpers/multimedia-downloader/implementations/squid/https-ssl-bump/overlays/${PLATFORM}
kubectl set image deployment/multimedia-downloader squid=${SQUID_IMAGE_REGISTRY}/squid-ssl-bump:dev
kubectl apply -f helpers/multimedia-downloader/service.yaml
kubectl rollout status deployment/multimedia-downloader --timeout=120s
```

**Step 3: verify**

Deploy the CA-trusting test client, run the same HTTPS request twice, then read the cache status from the Squid log. Both requests return `200`; the log shows `TCP_MISS` for the first and `TCP_MEM_HIT` (or `TCP_HIT`) for the second.
The test client is a curl Deployment built with the same `client-trust` Component that production clients use (see below):

```bash
kubectl apply -k helpers/multimedia-downloader/implementations/squid/test
kubectl rollout status deployment/curl-ssl-test --timeout=120s
kubectl exec deployment/curl-ssl-test -- curl -sf -o /dev/null -w "%{http_code}\n" https://images.dog.ceo/breeds/poodle-standard/n02113799_2280.jpg
kubectl exec deployment/curl-ssl-test -- curl -sf -o /dev/null -w "%{http_code}\n" https://images.dog.ceo/breeds/poodle-standard/n02113799_2280.jpg
kubectl logs -l app=multimedia-downloader -c squid --tail=5 | grep n02113799_2280.jpg
```

#### Configuring Client Pods (Production)

To route a real workload's traffic through the SSL Bump proxy, you must inject the Squid CA and proxy environment variables. Add the [client-trust](https-ssl-bump/client-trust/) Component to your client's Kustomization. It patches every Deployment in that Kustomization:

```yaml
components:
  - path/to/helpers/multimedia-downloader/implementations/squid/https-ssl-bump/client-trust
```

The Component sets `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and `CURL_CA_BUNDLE` so OpenSSL-based clients (Python `ssl`/`aiohttp`, Go), Python `requests` and curl all trust the Squid CA. See the Component's [kustomization.yaml](https-ssl-bump/client-trust/kustomization.yaml) for the container-name requirement.

The proxy is reached through its Service's private ClusterIP. A client that guards against
server-side request forgery by blocking private address ranges must be told to allow them,
or its proxy connection fails with an error such as `address resolves to a blocked range`.
For the llm-d Coordinator this is the `allow_private_networks: true` parameter of the
`replace-media-urls` step in its pipeline configuration.
