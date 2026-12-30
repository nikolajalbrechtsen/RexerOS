# Show friends a demo

The **RexerOS demo** app is this dashboard with a pretend server inside the web page. Visitors can click everything:
nothing is real, nothing they type leaves their browser, and loading the page again starts over.

It runs in a container of its own and has no connection to your server, so you can make it public.

1. Open **App store**, find **RexerOS demo** and choose **Install**.
2. When it is done, its address is shown under **Installed**, such as `http://192.168.1.60:8090`.
3. Give that container a fixed address in your router (DHCP reservation), so that the tunnel keeps finding it. Its MAC
   address is on its page under **Containers**.

## With a Cloudflare Tunnel

In the Cloudflare dashboard, open your tunnel and add a public hostname (also called a published application):

| Field | Value |
|---|---|
| Subdomain and domain | for example `demo` and `example.com` |
| Type | `HTTP` |
| URL | the address of the demo, such as `192.168.1.60:8090` |

Use the demo's own address here, never the server's address with port 8006: that is the real dashboard.

After you update RexerOS, open **App store > RexerOS demo > Manage** and choose **Update** to bring the demo to the same version.
