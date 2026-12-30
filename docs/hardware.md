# Install RexerOS on a computer

You need a 64-bit PC with a wired network connection, 8 GB of memory or more, and a disk that may be erased.

1. **Make the USB stick.** Write `rexeros-0.4.4-amd64.iso` to a USB stick of 1 GB or more with balenaEtcher, or
   with Rufus in *DD image* mode. This erases the stick.
2. **Set the BIOS.** Turn Secure Boot **off** and virtualization **on** (Intel VT-x, or AMD SVM).
   Turn VT-d or AMD IOMMU on as well if a VM should get a graphics card.
3. **Install.** Start from the stick and answer the questions. The disk you choose is erased completely. If the
   screen goes black, restart and pick *basic graphics* in the first menu.
4. Remove the stick when it asks you to. The screen then shows the dashboard's address. Sign in as `root`.
5. Open **Settings** in the dashboard and choose **Check now**. See [Updates](updates.md).

Wireless cards cannot be used for the server's own network.
