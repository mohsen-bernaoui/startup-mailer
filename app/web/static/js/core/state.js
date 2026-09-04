import { toast } from './dom.js';

const CAMPAIGN_KEY = 'mailer.campaign';

export function rememberCampaign(id) {
  state.campaignId = id;
  try {
    if (id) localStorage.setItem(CAMPAIGN_KEY, String(id));
    else localStorage.removeItem(CAMPAIGN_KEY);
  } catch { /* private mode, or storage disabled - the session still works */ }
}

export function rememberedCampaign() {
  try {
    return Number(localStorage.getItem(CAMPAIGN_KEY)) || null;
  } catch { return null; }
}

export const state = {
  view: 'dashboard',
  campaignId: null,
  page: 1,
  perPage: 100,
  picks: new Set(),
  filters: {},
  sources: [],
  templates: [],
  stream: null,
  //: Which triage view is showing: '' for the undecided queue, otherwise
  //: 'dropped' | 'kept' | 'fixed' | 'any'. Changes what a row's actions mean.
  triageView: '',
  //: Last /queue/upcoming payload, so the live stream can settle a row without
  //: refetching the whole projection.
  upNext: null,
};

export function requireCampaign() {
  if (!state.campaignId) { toast('Create or select a campaign first', 'warn'); return false; }
  return true;
}
