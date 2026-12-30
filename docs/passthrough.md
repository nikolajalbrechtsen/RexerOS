# Give a graphics card or another PCI device to a VM

The VM then uses the device directly, and the server cannot use it any more.

1. In the server's BIOS, turn on **VT-d** (Intel) or **AMD-Vi / IOMMU** (AMD).
2. In the dashboard, open **System > Devices for VMs**. If it offers *Turn on*, choose it and restart.
3. Choose **Reserve** at the device and restart the server.
4. Shut the VM down, open it, and choose **Devices**. Use a VM with UEFI firmware for graphics cards.
5. Start the VM and install the maker's driver in it.

Good to know:

- Devices in one IOMMU group always move together. If a group holds something the server needs, none of
  its devices can be reserved. Another slot on the mainboard often helps.
- With only one graphics card, the server's own screen goes dark at the restart. The dashboard still works.
- To get a device back without the dashboard, delete its line in `/etc/rexeros/passthrough.conf`, run
  `update-initramfs -u -k all` and restart.
- A restored copy of a VM does not get the device.

If RexerOS runs inside Proxmox, first pass the device from Proxmox to the RexerOS VM, and set that VM's machine
type to q35 with vIOMMU *Intel*.
