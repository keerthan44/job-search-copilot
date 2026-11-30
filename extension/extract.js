// Pulls {url, company, role, ats} from a job page. Shared by content.js and the popup.
// To support a new ATS: add it to ATS_HOSTS (and manifest.json matches); add an extractFor branch if needed.
(() => {
  const text = (sel) => document.querySelector(sel)?.textContent?.trim() || null;
  const meta = (prop) => document.querySelector(`meta[property="${prop}"]`)?.content?.trim() || null;

  // Keep in sync with ATS_HOSTS in jobsearch/urls.py.
  const ATS_HOSTS = {
    greenhouse: ["greenhouse.io"],
    lever: ["lever.co"],
    ashby: ["ashbyhq.com"],
    workable: ["workable.com"],
    linkedin: ["linkedin.com"],
    wellfound: ["wellfound.com"],
    rippling: ["rippling.com"],
    gem: ["gem.com"],
    workday: ["myworkdayjobs.com", "myworkday.com"],
    icims: ["icims.com"],
    smartrecruiters: ["smartrecruiters.com"],
    bamboohr: ["bamboohr.com"],
    jobscore: ["jobscore.com"],
    jobvite: ["jobvite.com"],
    breezy: ["breezy.hr"],
    recruitee: ["recruitee.com"],
    teamtailor: ["teamtailor.com"],
    pinpoint: ["pinpointhq.com"],
    micro1: ["micro1.ai"],
  };

  function detectAts(host) {
    for (const [ats, hosts] of Object.entries(ATS_HOSTS)) {
      if (hosts.some((h) => host === h || host.endsWith("." + h))) return ats;
    }
    return null;
  }

  // Pure: company/role from a page title. Exported for tests.
  function parseTitle(ats, title) {
    title = (title || "").replace(/^\(\d+\)\s*/, "").trim();
    let m;
    if (ats === "greenhouse" && (m = title.match(/^Job Application for (.+?) at (.+)$/i)))
      return { role: m[1], company: m[2] };
    if (ats === "lever" && (m = title.match(/^(.+?) - (.+)$/))) return { company: m[1], role: m[2] };
    if (ats === "linkedin" && (m = title.match(/^(.+?) \| (.+?) \| LinkedIn$/))) return { role: m[1], company: m[2] };
    if ((m = title.match(/^(.+?)\s+(?:@|at)\s+(.+)$/i))) return { role: m[1], company: m[2] };
    return { role: null, company: null };
  }

  // The page's schema.org JobPosting, which job boards and career sites put there for Google Jobs:
  // {company: hiringOrganization.name, role: title}. On a job board (Himalayas, ...) og:site_name is
  // the board, so this comes first.
  function jobPosting() {
    const find = (node) => {
      if (!node || typeof node !== "object") return null;
      if (Array.isArray(node)) return node.map(find).find(Boolean) || null;
      const type = [].concat(node["@type"] || []);
      if (type.includes("JobPosting")) return node;
      return find(node["@graph"]);
    };
    for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
      try {
        const job = find(JSON.parse(s.textContent));
        if (job) {
          const org = [].concat(job.hiringOrganization || [])[0];
          const company = typeof org === "string" ? org : org?.name;
          return { company: company?.trim() || null, role: (job.title || "").trim() || null };
        }
      } catch {}
    }
    return { company: null, role: null };
  }

  function extractFor(ats) {
    const fromTitle = parseTitle(ats, document.title);
    switch (ats) {
      case "greenhouse":
        return {
          role: text(".app-title") || text(".job__title h1") || fromTitle.role || text("h1"),
          company: fromTitle.company || text(".company-name")?.replace(/^at\s+/i, ""),
        };
      case "lever":
        return { role: text(".posting-headline h2") || fromTitle.role, company: fromTitle.company };
      case "linkedin":
        return {
          role: text(".job-details-jobs-unified-top-card__job-title") || fromTitle.role,
          company: text(".job-details-jobs-unified-top-card__company-name") || fromTitle.company,
        };
      case "micro1": // jobs.micro1.ai: the title is "<role> | Apply on Job", og:site_name "micro1 Job Portal"
        return { role: text("h1") || document.title.split(" | ")[0] || null, company: "micro1" };
      default: {
        const posting = jobPosting();
        return {
          role: text("h1") || posting.role || fromTitle.role,
          company: posting.company || fromTitle.company || meta("og:site_name"),
        };
      }
    }
  }

  function jsExtract() {
    const ats = detectAts(location.hostname);
    const { role, company } = extractFor(ats);
    // Company may be null: the server derives it from the ATS URL slug.
    return { url: location.href, ats, role: role || null, company: company || null };
  }

  globalThis.jsExtract = jsExtract;
  globalThis.jsParseTitle = parseTitle;
})();
