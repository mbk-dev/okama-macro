# Indian headline CPI across the 2024 rebasing

The [MoSPI CPI API](https://esankhyiki.mospi.gov.in/macroindicators?product=cpi&tab=api)
accepts multiple years and months in a single request. The
[OpenAPI definition](https://esankhyiki.mospi.gov.in/layout/swagger_user_cpi.yaml)
documents these filters and the 100-row page limit.

## Independent check on 31 December 2026

Compare the All India combined general index from the API with the Combined
index column of Annexure IV in the
[November bulletin](https://mospi.gov.in/uploads/latestReleases/latest_release_1797244360891_8394876e-f412-48b4-b0b5-0ebbf643aa45_Press_Release_of_CPI_for_November_2026.pdf).
The bulletin is a separate publication of the same official statistic.
November is provisional, so a later publication may revise that observation.

Request `getCPIData` with base year 2024, series Current, state 1, sector 3,
division 0, both years 2025 and 2026, all twelve month codes, page 1 and limit
100. Select the headline rows with no group. Sort by year and month and check
for duplicates and gaps. All 23 levels from January 2025 through November 2026
matched at the published two decimals. The API returned one page.

## Month-on-month changes

The last index level on the 2012 base was 198.0 in December 2025.
The same month on the 2024 base was 104.10. Use the ratio of the two levels
to rescale the newer series, preserving all levels through December 2025.
January 2026 must use `104.45 / 104.10 - 1`. The January change rounds to
0.0034 as a fraction.

The frozen feed supplied 156 monthly levels from January 2013 through
December 2025. Combining them with the eleven newer levels gives 167 levels
and 166 month-on-month changes. To check the result independently, compute
the changes separately on each base with decimal arithmetic and take the
new changes only from January 2026 onward.

Replaying the public responses through `okama_macro.get('INR.INFL')` reproduced
all 166 consecutive month-on-month changes from February 2013 through
November 2026 to four decimal places. The replay made three requests against
the saved responses, including the empty terminal page of the frozen feed.
