/* Refreshing the campaign screen, without the parts having to import the screen.

   `loadCampaignDetail` lives with the rest of the campaign hub, and the source
   picker, the rotation panel and the readiness report all call it after they
   change something. Importing it directly would make each of them cyclic with
   the module that imports them back. The screen registers its loader here once
   and the parts call this instead. */

let refresh = async () => {};

export function setCampaignRefresh(fn) {
  refresh = fn;
}

export function refreshCampaign() {
  return refresh();
}
