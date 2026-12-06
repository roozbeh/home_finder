# Flip Finder buyer site rollout

Local staging and production read `mls.mls_listings` directly through the dedicated read-only Atlas account. The app evaluates MLS display permissions for search, detail, map previews, and media. Apache proxies public pages to `flips_public` and `/admin` to the separate private `flips_admin` app.

## Local Atlas staging

From the repository root:

```sh
docker compose -p homefinder-atlas-staging -f data_service/docker-compose.buyer-atlas-staging.yml up -d --build
```

Open [search on port 8092](http://127.0.0.1:8092/homes). The ignored `data_service/buyer-atlas-staging.env` supplies `BUYER_ATLAS_URI` and `FLIP_UI_SECRET_KEY`. The production Compose file also runs locally on port 8091 with those settings.

## MLS display policy

In the read-only MLS policy directory, provide `live-policy.json` with a `sources` object keyed by the exact feed `SOURCE_MLS` value. Each authorized source needs:

- `production_approved`, `basis`, `effective`, `refresh_by`, and a source-level `allow` object.
- `internet_display_values`, mapping each reviewed `details.INTERNET_DISPLAY` value to its permitted field names. An unknown or omitted value excludes the listing. `internet_sites_values` must also permit the listing’s site-display setting. The default recognized value is `Yes - All Sites`. The reader excludes listings with `No - No Sites`. Select the address and geolocation fields only where the value permits both. Confirm the official meanings for each source.
- `listing_refresh_hours`, the maximum age of the active summary. The optional `permission_refresh_hours` sets the maximum age of the permission-bearing detail and defaults to the same interval. Refresh the details with the existing MLS worker. A recently seen summary alone cannot renew an old permission.
- `credit_name` for the approved source label where needed. Use optional `reviewed_listings` entries keyed by `SOURCE_MLS:LISTING_ID` to attach rights-cleared, re-encoded images and reviewed analysis. Enable `publish_source_photos` where the agreement allows photos to be served from the source CDN. The buyer server fetches only from its allowlisted media hosts, removes metadata and rechecks publication before returning bytes. These features also require permission in both source and listing policy.

Approve each source and field mapping with the responsible broker. Record scope, attribution, permission effective times, refresh deadlines, and seller opt-outs. Review authorization for derived analysis and access to any additional data separately. Keep policy files, approved local assets, and the existing opaque ID key outside Git.

## Production

On AWS, run from `data_service`:

```sh
docker-compose --env-file /mnt/extra500/flip_finder/buyer-public/compose.env \
  -p flip-buyer -f docker-compose.buyer-production.yml up -d --build buyer-public
```

`BUYER_PRODUCTION_ENV_FILE` points to the protected buyer-only env file. `BUYER_PUBLISH_INPUT_DIR` points to the existing policy and opaque ID key. Verify the app on loopback, then verify search, listings, media, and authenticated admin access through HTTPS. Keep the Apache configuration backup and any previously verified Atlas application image available for rollback.

### Public V3 filters

The optional `public-v3.json` file in the existing publication input directory
is the filter-only projection of the local published V3 snapshots. Run
`bash ops/aws/publish_public_v3.sh` from the extraction host to publish saved
results without invoking Gemma. Use `--refresh` with the existing local V3
runtime to run the incremental refresh first. The public container needs no
new credentials, Atlas grants, model files, or evidence photographs.

Before activation, record each approved source and Internet Display mapping in
the live MLS policy. The scoped grants `flip_potential` and `kitchen_type`
must appear both in source `allow` and in the relevant
`internet_display_values` arrays. Flip Potential also requires facts
permission. Kitchen Type requires media permission and a current gallery
matching the saved extraction. These grants only affect the two filters.
The rank denominator remains the full V3 scored inventory. Missing
observations remain searchable when their filters are cleared.

## Flip Finder investment estimates

The analysis worker publishes its saved results after a successful preview refresh when the analysis output directory has a `production-publish-host` file containing the production SSH destination. This is set once on the analysis workstation. The same hook runs after renovation or resale updates. Every completed refresh replaces the previous public snapshot atomically.

The exporter sends Flip Finder's preliminary estimates, scenario inputs, and budget breakdown. It excludes comparable-sale records, original listing material and private evidence. Production reads the resulting `operator-investment.json` next to the MLS policy. Each request still checks the listing's public display grants and that the saved estimate matches the current listing facts and gallery. Search shows a recommendation only when the same calculator can produce a positive purchase price with the available resale estimate.

### Offline valuation refresh

Run `python -m valuation_backfill` in the existing investment worker environment to refresh the saved pilot and its chronological validation. After validation, run `python -m valuation_backfill --inventory --publish`. This reuses saved renovation assessments, persists each valuation as it finishes, and publishes in batches in V3 rank order. Repeating the command resumes the same dated run. The sales cache, coverage report, and publication destination stay in the existing private analysis output directory.
