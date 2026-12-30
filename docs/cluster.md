# Several servers

From version 0.4, two or more RexerOS servers can form a cluster. You sign in to any one of them and manage them
all, and you can move VMs, containers and apps between them.

## Add a server

1. Install RexerOS 0.4 or newer on both servers. They must reach each other on port 8006.
2. In the dashboard of the first one, open **Servers**, choose **Add a server** and enter the other one's address.
3. Compare the fingerprint with the one on the other server's own screen, or on its **Servers** page. If they
   differ, something else is answering at that address.
4. Enter the other server's root password. It is used once and not stored.

Repeat this for more servers. Choose which one you are looking at with the list at the top of the page.

**Members trust each other completely.** An administrator of one server is an administrator of all, and somebody who
breaks into one can reach the others. Users and their passwords stay separate on each server; your role on the
server where you signed in counts everywhere.

## Move a guest

Open the VM or container and choose **Move**. The guest is only deleted on the old server after the new one has all of
it. If something goes wrong before that, it stays where it was.

| Guest | How it moves |
|---|---|
| Running VM | While it runs: the disk and memory are copied first, and the switch takes a moment |
| VM that is off | With its snapshots |
| Container or app | It stops, moves with its snapshots, and starts again |

It keeps its name, network card address and firewall rules, and its ID if that is free. Backups stay on the old server.

A VM can move while it runs if:

- it has no snapshots and uses no device of the server (passthrough);
- the disc image in its drive is also on the other server, or the drive is empty;
- both servers have the same processor model, or its processor type is **Portable** (under **Edit**, while it is
  off). Portable leaves out newer processor features, so some programs run slower.

Otherwise choose *Shut down, move, start again*.

## When something changes

- **A server got another address:** the others find it again by themselves within a few seconds, as long as they
  can be reached at theirs. If not, choose **Address** next to it.
- **A server was installed again:** remove it and add it once more.
- **Remove a server:** all the other servers must be on, because they get a new key. A server that was off when it was
  removed still believes that it is a member; choose **Leave the cluster** on it.

If a server fails, its guests do not start on another one by themselves. That is planned for a later version; until
then, restore them from a backup.
