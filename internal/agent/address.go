package agent

import (
	"net/netip"
	"regexp"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/bootstrap"
)

var addressID = regexp.MustCompile(`^[a-f0-9]{32}$`)

func validAddressTask(host *api.VXNIPHost, request bootstrap.Request) bool {
	plan, recovery := request.Address, host.Status.AddressRecovery
	if plan == nil || recovery == nil || host.Status.Claim == nil || !host.Spec.ManagedAddress || plan.Attempt < 0 || plan.Attempt > 3 ||
		host.Spec.ConnectionMode != "Agent" || !addressID.MatchString(plan.ID) ||
		request.OwnerUID != string(host.Status.Claim.UID) || recovery.OwnerUID != host.Status.Claim.UID ||
		recovery.ID != plan.ID || recovery.FromIP != plan.FromIP || recovery.ToIP != plan.ToIP ||
		(plan.FromIP != host.Spec.NodeIP && plan.ToIP != host.Spec.NodeIP) ||
		plan.ToIP != host.Status.ReportedNodeIP || (recovery.Phase != "Prepared" && recovery.Phase != "Applied") {
		return false
	}
	from, err := netip.ParseAddr(plan.FromIP)
	if err != nil || !from.Is4() || !from.IsGlobalUnicast() {
		return false
	}
	to, err := netip.ParseAddr(plan.ToIP)
	return err == nil && to.Is4() && to.IsGlobalUnicast() && to != from
}
