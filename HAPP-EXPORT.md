# HAPP export

The exporter in `source/happ_export.py` creates `githubmirror/happ.txt` from
PulseProxy's already-generated feeds in the `main` branch.

## Subscription URL

`https://raw.githubusercontent.com/pie-with-jam/PulseProxy/happ-experemental/githubmirror/happ.txt`

Import this URL in HAPP as a standard subscription. The body contains
`#profile-title: Pulse VPN` and `#profile-update-interval: 1`, followed by the
main-node and white-list-bypass sections.

## Source and verification

- Main VPN nodes are sampled only from `main/githubmirror/1.txt` through
  `main/githubmirror/29.txt`.
- White-list-bypass nodes are sampled only from `main/githubmirror/30.txt`;
  the exporter also recognizes `ru-whitelist.txt`, the planned replacement name.
- TCP latency is measured first, and country is determined from the actual
  connected peer IP.
- Candidates then undergo a real proxy HTTP GET through the existing PulseProxy
  Xray adapter. The exporter tries the next candidate after a failed GET.
- The selector prioritizes one node per country. It permits repeated countries
  only to fill remaining slots when nine distinct working countries are not
  available.
- The current `src.proxy_probe` implementation only converts VLESS, VMess,
  Trojan and Shadowsocks into Xray outbounds. Other schemes are skipped rather
  than published without a proxy-GET result.

## GeoIP attribution

Country lookup uses DB-IP Lite IP-to-Country CSV, downloaded at build time and
not committed to this repository. DB-IP Lite is licensed under Creative Commons
Attribution 4.0 International. Attribution: [IP Geolocation by DB-IP](https://db-ip.com).
