# Derive competition match state from append-only evidence

Competition metadata is stored as immutable provider observations and resolved read-only at an explicit as-of time, rather than overwritten in one current-state row. The module and schema use generic competition-state names but initially support only UCL, UEL, and UECL; domestic-cup persistence and prediction remain unchanged until a separately governed migration because sharing their mutable semantics now would make historical leakage and provider conflicts difficult to audit or reverse.
