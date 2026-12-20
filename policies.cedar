@id("permit_other_side_view")
permit (
    principal == Guest::"invitee",
    action == Action::"viewOtherSide",
    resource
)
when {
    resource.allowOtherSide &&
    context.now < resource.expiresAt
};

@id("permit_sender_view_flip")
permit (
    principal == Guest::"invitee",
    action == Action::"flipToSenderView",
    resource
)
when {
    resource.allowSenderView &&
    context.now < resource.expiresAt
};

@id("permit_print_postcard")
permit (
    principal == Guest::"invitee",
    action == Action::"printPostcard",
    resource
)
when {
    resource.allowPostcard &&
    context.now < resource.expiresAt
};

@id("permit_creator_full_access")
permit (
    principal == Creator::"owner",
    action,
    resource
);
