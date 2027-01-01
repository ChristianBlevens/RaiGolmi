#!/bin/sh
# This boot's raigolmid has answered, so its image has proven itself: the trial setup.ps1 gave it
# (common.ps1 $armTrial) is over. The image before it stays, to go back to by hand (`bootc
# rollback`), until the next upgrade has proven itself; setup.ps1 holds an older one until then, for
# an upgrade that is undone (common.ps1 $settleTrial). Nothing when this boot is
# itself the one before, chosen because the newer image failed.
set -eu
case "$(ostree admin status | head -n 1)" in
  '* '*) ;;
  *) echo "booted from the rollback, whose trial setup.ps1 settles"; exit 0 ;;
esac
# /boot is mounted read-only, so it is made writable for this command alone.
unshare -m sh -c 'mount -o remount,rw /boot && grub2-editenv - unset raigolmi_trial'
# What no image here holds any more: an upgrade drops the one before the last from the boot entries,
# and its files stay until something asks for them to go.
# rpm-ostree refuses while another transaction runs, such as setup.ps1 settling the same trial
# (common.ps1 $settleTrial, which waits on this one the same way).
for try in $(seq 30); do
  rpm-ostree cleanup --base && exit 0
  [ "$try" -lt 30 ] || exit 1
  sleep 10
done
