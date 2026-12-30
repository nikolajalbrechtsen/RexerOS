# Updates

You install RexerOS once. After that, updates go onto the installed server from the dashboard, and your VMs,
containers, apps and settings stay.

VMs, containers and apps keep running during an update; the dashboard restarts at the end. If the server
is a VM itself, take a snapshot of it first.

## From 0.3 and later

In 0.3.0 the page is **System > Updates**.

Everything is under **Settings > Updates**.

- **RexerOS:** choose *Install* when a new version is shown, or *Install from file* with the
  `rexeros-<version>-upgrade.img` file from the GitHub release.
- **System packages:** security and bug fixes from Debian. After a new kernel, the page asks for a restart.

**Check now** looks for updates right away. The server also looks once a day, shows *Update* in the menu, and never installs anything by itself.

While the GitHub project is private, the server needs a token to see the releases. On GitHub, open
**Settings > Developer settings > Fine-grained tokens**, make a token for the RexerOS repository only, with
read-only access to *Contents*, and enter it in RexerOS under **Settings > Update settings > Change**. Without a
token, *Install from file* still works.

Only files signed by the project are installed, and never an older version. If the new dashboard does not
start within about a minute, the server goes back to the previous version by itself.

## From 0.1 or 0.2

1. Download `rexeros-0.3.1-upgrade.img` from the GitHub release.
2. In the dashboard, choose **Storage > Upload image** and pick the file.
3. Open **System > Shell** and run:

   ```sh
   bash /var/lib/rexeros/isos/rexeros-0.3.1-upgrade.img
   ```

4. Sign in again. You can delete the file under **Storage**.

From 0.2 this takes about a minute. From 0.1 it can take 20 minutes, because ZFS is compiled; restart the
server afterwards.

If an update stops, start it again. The details are in `/var/log/rexeros-upgrade.log`.
