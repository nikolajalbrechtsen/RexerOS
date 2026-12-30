# Upgrade from 0.1 to 0.2

VMs, containers and apps keep running during the upgrade. The server needs internet access, and the
upgrade takes 5 to 20 minutes because ZFS is compiled for your kernel. If the server itself is a VM, take a
snapshot of it first.

1. Download `rexeros-0.2.0-upgrade.img` from the GitHub release.
2. In the dashboard, choose **Storage > Upload image** and pick the file. It is a script; the `.img`
   ending is there because 0.1 only accepts image files.
3. Open **System > Shell** and run:

   ```sh
   bash /var/lib/rexeros/isos/rexeros-0.2.0-upgrade.img
   ```

4. The dashboard restarts at the end. Reload the page and sign in again.
5. Restart the server when it suits you. If you do not, shut down and start each VM and container once, so
   that its firewall can be used.

If the upgrade stops, run the same command again. The details are in `/var/log/rexeros-upgrade.log`.
Afterwards you can delete the file under **Storage**.
